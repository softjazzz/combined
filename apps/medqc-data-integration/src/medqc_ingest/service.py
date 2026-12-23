"""抽取、发布与只读检查的应用编排。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from medqc_ingest.domain import (
    INTERFACE_REGISTRY,
    ErrorKind,
    IngestError,
    InterfaceSpec,
    KeyTracker,
    PublishLineage,
    RunMode,
    build_records,
    canonical_json,
    normalize,
    project_record,
    schema_signature,
    sha256_hex,
    validate_interface_columns,
)
from medqc_ingest.exam_duplicates import INTERFACE as EXAM_INTERFACE
from medqc_ingest.exam_duplicates import ExamObservations, ExamSelection
from medqc_ingest.ports import (
    CdmRepository,
    CheckRepository,
    IngestRepository,
    PublishAuditRepository,
    SourceAdapter,
)
from medqc_ingest.supply_versions import DUAL_CLOCK, ORDER_REVIEWS, REVIEW_INTERFACES, dual_reason


@dataclass(frozen=True)
class ExtractResult:
    batch_id: int | None
    counts: dict[str, int]
    schema_hash: str
    checkpoint_state: str
    rows_scanned: int = 0
    rows_excluded: int = 0


@dataclass(frozen=True)
class PublishResult:
    publish_batch_id: int
    schema_hash: str
    selected: int
    written: int
    rows_excluded: int = 0


def _partition(observations, exam, repository, batch_id, interface, counts):
    """全批 EOF 后逐键裁决，待核组的首行也不进 raw。"""
    selected = []
    for key, group in observations.groups.items():
        total = observations.counts[key]
        if interface in DUAL_CLOCK and len(group) == 1:
            ordinal, record = next(iter(group.values()))
            reason = dual_reason(interface, None, record.payload)
            if not reason:
                selected.append(ExamSelection(ordinal, record, total))
                continue
        elif total == 1:
            ordinal, record = next(iter(group.values()))
            selected.append(ExamSelection(ordinal, record, 1))
            continue
        else:
            reason = "duplicate_key"
        if exam:
            one = ExamObservations()
            one.groups[key], one.counts[key] = group, total
            try:
                selected.extend(one.resolve())
                continue
            except IngestError as error:
                if error.location not in {
                    "exam_duplicate_clinical_conflict", "exam_duplicate_order_unproven"
                }:
                    raise
                reason = error.location
        if repository is not None:
            for digest in group:
                repository.record_review(
                    batch_id, interface, key, digest, reason, observations.frequencies[key, digest]
                )
        counts["review_keys"] = counts.get("review_keys", 0) + 1
        counts["review_rows"] = counts.get("review_rows", 0) + total
    return selected


class ExtractService:
    def __init__(
        self,
        source_factory: Callable[[], SourceAdapter],
        repository: IngestRepository | None,
        chunk_size: int,
        *,
        preview_review: bool = False,
        selector: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self._source_factory = source_factory
        self._repository = repository
        self._chunk_size = chunk_size
        self._selector = selector
        self._preview_review = preview_review

    def run(
        self,
        spec: InterfaceSpec,
        source_date: str,
        mode: RunMode,
        window_start: datetime,
        window_end: datetime,
    ) -> ExtractResult:
        if mode.writes_raw and self._repository is None:
            raise IngestError(ErrorKind.CONFIGURATION, "ingest_repository_required")

        # dry 即使被调用方误传仓储，也不允许打开 PG 或建立批次。
        repository = self._repository if mode.writes_raw else None
        source: SourceAdapter | None = None
        cursor = None
        batch_id: int | None = None
        locked = False
        data_started = False
        counts = {"fetched": 0, "inserted": 0, "updated": 0, "unchanged": 0}
        schema_hash = ""
        checkpoint_state = "n/a" if mode is RunMode.DRY else "held"
        scanned = excluded = 0

        try:
            if repository is not None:
                repository.connect_control()
                if not repository.acquire_lock(f"extract:{spec.name}"):
                    raise IngestError(ErrorKind.LOCK, "extract_lock_busy")
                locked = True
                batch_id = repository.start_batch(
                    spec.name, window_start, window_end, spec.evidence_version
                )

            source = self._source_factory()
            source.open()
            if spec.argument_count not in (1, 2):
                raise IngestError(ErrorKind.CONFIGURATION, "source_argument_count")
            cursor = source.query(spec, (source_date,) * spec.argument_count)
            columns = validate_interface_columns(spec, cursor.columns)
            schema_hash, columns = schema_signature(columns)

            split = (
                spec.name in REVIEW_INTERFACES and "source_revision" not in spec.source_columns
                and (
                    (mode is RunMode.REPLAY
                     and getattr(repository, "review_enabled", False) is True)
                    or (mode is RunMode.DRY and self._preview_review)
                )
            )
            dual = spec.name in DUAL_CLOCK and "source_revision" not in spec.source_columns
            split = split or dual
            exam = spec.name == EXAM_INTERFACE
            observations = ExamObservations() if exam or split else None
            if (exam and observations is not None and repository is not None
                    and batch_id is not None):
                repository.begin_exam_capture(batch_id, schema_hash, columns)

            if repository is not None:
                repository.begin_data()
                data_started = True
                repository.write_schema(spec.name, schema_hash, columns)

            from medqc_ingest.diagnosis import DiagnosisBatch, NAME
            from time import monotonic

            started = monotonic()
            diagnosis = DiagnosisBatch() if spec.name == NAME else None
            tracker = KeyTracker()
            while True:
                rows = cursor.fetchmany(self._chunk_size)
                if not rows:
                    break
                if spec.name == "web.summary_record":
                    from medqc_ingest.summary_values import validate_source_rows

                    validate_source_rows(columns, rows)
                scanned += len(rows)
                if self._selector is not None:
                    if any(len(row) != len(columns) for row in rows):
                        raise IngestError(ErrorKind.SCHEMA, "row_width_mismatch")
                    filtered = [
                        row for row in rows if self._selector(dict(zip(columns, row, strict=True)))
                    ]
                    excluded += len(rows) - len(filtered)
                    rows = filtered
                if diagnosis is not None:
                    diagnosis.add(spec, columns, rows)
                    counts["fetched"] += len(rows)
                    continue
                if observations is not None:
                    if any(len(row) != len(columns) for row in rows):
                        raise IngestError(ErrorKind.SCHEMA, "row_width_mismatch")
                    if exam and repository is not None and batch_id is not None:
                        repository.append_exam_observations(
                            batch_id,
                            observations.total + 1,
                            [
                                {c: normalize(v) for c, v in zip(columns, row, strict=True)}
                                for row in rows
                            ],
                        )
                    records = build_records(columns, rows, spec.key_fields)
                    observations.extend(records)
                    counts["fetched"] += len(records)
                    continue
                records = build_records(columns, rows, spec.key_fields)
                safecheck = bool(
                    spec.name == "web.surgery_safecheck_record" and spec.publish
                    and "surgeon_statement" in spec.publish.required_columns
                )
                if "source_revision" in spec.source_columns:
                    # 在数据事务内提前验证，错误版本不得取代当前 raw 或推进水位。
                    for record in records:
                        project_record(spec,record.payload,window_start)
                tracker.extend(record.source_key_hash for record in records)
                counts["fetched"] += len(records)
                if safecheck:
                    # 键唯一性检查覆盖被隔离的行，投影合同错误仍抛出。
                    accepted = []
                    for record in records:
                        try:
                            project_record(spec, record.payload, window_start)
                        except IngestError as exc:
                            if exc.kind != ErrorKind.KEY or exc.location != "safecheck_status":
                                raise
                            if repository is not None and batch_id is not None:
                                repository.record_review(
                                    batch_id, spec.name, record.source_key_hash,
                                    record.row_hash, exc.location, 1,
                                )
                            for name in ("review_keys", "review_rows"):
                                counts[name] = counts.get(name, 0) + 1
                        else:
                            accepted.append(record)
                    records = accepted
                if repository is not None and batch_id is not None:
                    part = repository.upsert_raw(
                        spec.name,
                        schema_hash,
                        records,
                        batch_id,
                        window_start,
                        window_end,
                        **({"safecheck": True} if safecheck else {}),
                    )
                    if safecheck:
                        for name in ("review_keys", "review_rows"):
                            if part.get(name):
                                counts[name] = counts.get(name, 0) + int(part[name])
                    for reason in ORDER_REVIEWS:
                        if part.get(reason):
                            if mode is not RunMode.REPLAY:
                                raise IngestError(ErrorKind.KEY, "supply_version_not_newer")
                            counts[reason] = counts.get(reason, 0) + int(part[reason])
                    for name in ("inserted", "updated", "unchanged"):
                        counts[name] += int(part[name])

            if diagnosis is not None:
                accepted = diagnosis.choose(spec, repository, batch_id, schema_hash, counts, window_start)
                if repository is not None and batch_id is not None:
                    for offset in range(0, len(accepted), self._chunk_size):
                        part = repository.upsert_raw(
                            spec.name, schema_hash, accepted[offset : offset + self._chunk_size],
                            batch_id, window_start, window_end,
                        )
                        for name in ("inserted", "updated", "unchanged"):
                            counts[name] += int(part[name])
                counts["diag_ms"] = int((monotonic() - started) * 1000)
            if observations is not None:
                if exam and repository is not None and batch_id is not None:
                    repository.complete_exam_capture(batch_id, observations.total)
                selection = (_partition(observations, exam, repository, batch_id, spec.name, counts)
                             if split else observations.resolve())
                if "source_revision" in spec.source_columns:
                    for candidate in selection:
                        project_record(spec,candidate.record.payload,window_start)
                counts.update(
                    canonical=len(selection),
                    duplicate_observations=(
                        observations.total - len(selection) - counts.get("review_rows", 0)
                    ),
                )
                if repository is not None and batch_id is not None:
                    if exam:
                        repository.write_exam_selection(batch_id, selection)
                    for offset in range(0, len(selection), self._chunk_size):
                        part = repository.upsert_raw(
                            spec.name,
                            schema_hash,
                            [s.record for s in selection[offset : offset + self._chunk_size]],
                            batch_id,
                            window_start,
                            window_end,
                        )
                        for name in ("inserted", "updated", "unchanged", *ORDER_REVIEWS,
                                     "review_keys", "review_rows"):
                            if part.get(name):
                                counts[name] = counts.get(name, 0) + int(part[name])

            if repository is not None and batch_id is not None:
                # 日批按日期回放；连续增量遇待核保留原窗口，不能跳过未解决的键。
                if mode.advances_checkpoint and not (
                    (dual or spec.name == "web.surgery_safecheck_record") and counts.get("review_rows")
                ):
                    advanced = repository.advance_checkpoint(
                        spec.name, window_start, window_end, batch_id
                    )
                    checkpoint_state = "advanced" if advanced else "held"
                repository.commit_data()
                data_started = False
                repository.mark_batch_succeeded(batch_id, counts, checkpoint_state)

            return ExtractResult(batch_id, counts, schema_hash, checkpoint_state, scanned, excluded)
        except IngestError as exc:
            self._record_extract_failure(repository, batch_id, data_started, exc)
            raise
        except Exception:
            controlled = IngestError(ErrorKind.UNEXPECTED, "extract_run")
            self._record_extract_failure(repository, batch_id, data_started, controlled)
            raise controlled from None
        finally:
            if cursor is not None:
                cursor.close()
            if source is not None:
                source.close()
            if repository is not None:
                repository.drop_data()
                if locked:
                    repository.release_lock(f"extract:{spec.name}")
                repository.close()

    @staticmethod
    def _record_extract_failure(
        repository: IngestRepository | None,
        batch_id: int | None,
        data_started: bool,
        exc: IngestError,
    ) -> None:
        if repository is None:
            return
        if data_started:
            with suppress(Exception):
                repository.rollback_data()
        if batch_id is not None:
            with suppress(Exception):
                repository.mark_batch_failed(batch_id, exc.kind, exc.location)


class PublishService:
    def __init__(
        self,
        audit_repository: PublishAuditRepository,
        cdm_repository: CdmRepository,
        chunk_size: int,
        *,
        selector: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self._audit = audit_repository
        self._cdm = cdm_repository
        self._chunk_size = chunk_size
        self._selector = selector

    def run(self, spec: InterfaceSpec) -> PublishResult:
        publish = spec.publish
        from medqc_ingest.field_restore import fields_for
        if publish and fields_for(spec.name, publish):
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "overlay_requires_v2")
        if (spec.name == "web.anesthesia_record" and publish
                and "anesthesia_method" in publish.required_columns):
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "anesthesia_requires_v2")
        if publish is None or spec.publish_target != publish.qualified_name:
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "unsupported_publish_target")

        publish_batch_id: int | None = None
        cursor = None
        locked = False
        audit_data_started = False
        cdm_started = False
        selected = 0
        written = 0
        schema_hash = ""
        excluded = 0

        try:
            self._audit.connect_control()
            if not self._audit.acquire_lock(f"publish:{spec.name}"):
                raise IngestError(ErrorKind.LOCK, "publish_lock_busy")
            locked = True
            publish_batch_id = self._audit.start_publish(spec.name, spec.evidence_version)
            cursor = self._audit.open_verified_raw(spec.name, publish.source_key_fields)
            schema_hash = cursor.schema_hash
            if tuple(cursor.source_columns) != spec.source_columns:
                raise IngestError(ErrorKind.PUBLISH_CONTRACT, "raw_schema_mismatch")

            self._audit.begin_publish_data()
            audit_data_started = True
            self._cdm.begin()
            cdm_started = True
            guard = getattr(self._cdm, "ensure_legacy_publish_allowed", None)
            if guard is not None:
                guard(spec.name)
            effective_target = self._cdm.prepare_target_contract(publish)
            target_keys = KeyTracker()

            while True:
                records = cursor.fetchmany(self._chunk_size)
                if not records:
                    break
                if self._selector is not None:
                    filtered = [record for record in records if self._selector(record.payload)]
                    excluded += len(records) - len(filtered)
                    records = filtered
                    if not records:
                        continue
                projected = [
                    project_record(spec, record.payload, record.completed_at) for record in records
                ]
                target_keys.extend(
                    sha256_hex(canonical_json({field: row[field] for field in publish.primary_key}))
                    for row in projected
                )
                lineage = [
                    PublishLineage(
                        source_batch_id=record.source_batch_id,
                        source_key_hash=record.source_key_hash,
                        row_hash=record.row_hash,
                    )
                    for record in records
                ]
                selected += len(records)
                written += self._cdm.upsert_target(effective_target, projected)
                self._audit.write_publish_lineage(publish_batch_id, lineage)

            self._cdm.commit()
            cdm_started = False
            self._audit.commit_publish_data()
            audit_data_started = False
            self._audit.mark_publish_succeeded(publish_batch_id, schema_hash, selected, written)
            return PublishResult(publish_batch_id, schema_hash, selected, written, excluded)
        except IngestError as exc:
            self._record_publish_failure(publish_batch_id, audit_data_started, cdm_started, exc)
            raise
        except Exception:
            controlled = IngestError(ErrorKind.UNEXPECTED, "publish_run")
            self._record_publish_failure(
                publish_batch_id, audit_data_started, cdm_started, controlled
            )
            raise controlled from None
        finally:
            if cursor is not None:
                cursor.close()
            self._audit.drop_publish_data()
            if locked:
                self._audit.release_lock(f"publish:{spec.name}")
            self._cdm.close()
            self._audit.close()

    def _record_publish_failure(
        self,
        publish_batch_id: int | None,
        audit_data_started: bool,
        cdm_started: bool,
        exc: IngestError,
    ) -> None:
        if cdm_started:
            with suppress(Exception):
                self._cdm.rollback()
        if audit_data_started:
            with suppress(Exception):
                self._audit.rollback_publish_data()
        if publish_batch_id is not None:
            with suppress(Exception):
                self._audit.mark_publish_failed(publish_batch_id, exc.kind, exc.location)


class CheckService:
    def __init__(self, repository: CheckRepository, stale_minutes: int) -> None:
        self._repository = repository
        self._stale_minutes = stale_minutes

    def run(self) -> Sequence[tuple[str, bool, str]]:
        try:
            ingest = self._repository.check_ingest_contract(self._stale_minutes)
            targets = tuple(
                spec.publish for spec in INTERFACE_REGISTRY.values() if spec.publish is not None
            )
            cdm = self._repository.check_cdm_contract(targets)
            return tuple(ingest) + tuple(cdm)
        finally:
            self._repository.close()
