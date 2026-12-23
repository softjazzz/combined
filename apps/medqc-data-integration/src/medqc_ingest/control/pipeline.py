"""任务到原样抽取/发布引擎的桥接；不复制字段映射或写入算法。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from medqc_ingest.adapters.cache import OdbcSourceAdapter, create_source_adapter
from medqc_ingest.cohort import load_cohort
from medqc_ingest.config import PostgresSettings, SourceSettings
from medqc_ingest.control.admission import dated_units
from medqc_ingest.control.models import ControlError, SourceLimited
from medqc_ingest.control.profiles import ProfileCatalog
from medqc_ingest.control.runner import UnitFailure, safe_result
from medqc_ingest.domain import ErrorKind, IngestError, InterfaceSpec, RunMode
from medqc_ingest.periop_live import StrictLiveSource, known_vendor_failure
from medqc_ingest.periop_replay import VerifiedPublishCursor, explicit_window
from medqc_ingest.ports import (
    CdmRepository,
    IngestRepository,
    PublishAuditRepository,
    SourceAdapter,
)
from medqc_ingest.repositories.postgres import (
    PostgresCdmRepository,
    PostgresIngestRepository,
    PostgresRawPublishCursor,
    _connect,
)
from medqc_ingest.service import ExtractService, PublishService


@dataclass(frozen=True)
class PipelineBinding:
    source: SourceSettings | None
    ingest: PostgresSettings
    cdm: PostgresSettings
    chunk_size: int = 1000
    initial_incremental_start: date | None = None
    statement_timeout_seconds: int = 120
    cohort_directory: Path | None = None
    delivery_revision: str | None = None


class BoundedOdbcSource(OdbcSourceAdapter):
    """连接超时仍由原适配器负责；SQL超时在创建任何cursor前设置。"""

    def __init__(self, settings: SourceSettings, timeout_seconds: int) -> None:
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 3600:
            raise ControlError("configuration_error", "pipeline_statement_timeout")
        super().__init__(settings)
        self.timeout_seconds = timeout_seconds

    def open(self) -> None:
        super().open()
        try:
            if self._connection is None:
                raise RuntimeError
            self._connection.timeout = self.timeout_seconds
        except Exception:
            self.close()
            raise IngestError(ErrorKind.CONFIGURATION, "control_odbc_timeout") from None


class ExecutionRepository(IngestRepository, PublishAuditRepository, Protocol):
    def failure_identity(
        self, interface: str, evidence: str, phase: str
    ) -> tuple[int | None, str | None]: ...


class CorrelatedRepository(PostgresIngestRepository):
    def __init__(self, settings: PostgresSettings, spec: InterfaceSpec, strict: bool) -> None:
        super().__init__(settings)
        self.spec, self.strict = spec, strict

    def open_verified_raw(
        self, interface: str, target_key_fields: Sequence[str]
    ) -> PostgresRawPublishCursor:
        cursor = super().open_verified_raw(interface, target_key_fields)
        return VerifiedPublishCursor(cursor, self.spec) if self.strict else cursor

    def failure_identity(
        self, interface: str, evidence: str, phase: str
    ) -> tuple[int | None, str | None]:
        # 不使用max(batch_id)或“最新一行”；关联标记唯一到本次单元尝试。
        table, field = (
            ("sync_ops.sync_batch", "batch_id")
            if phase == "extract"
            else ("sync_ops.publish_batch", "publish_batch_id")
        )
        with (
            closing(
                _connect(
                    self._settings, ErrorKind.INGEST_CONNECT, "control_correlation", readonly=True
                )
            ) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(
                f"SELECT {field},status FROM {table} "
                "WHERE interface_name=%s AND evidence_version=%s",
                (interface, evidence),
            )
            rows = cursor.fetchall()
        if len(rows) > 1:
            raise ControlError("correlation_conflict", "pipeline_batch_identity", 409)
        return (int(rows[0][0]), str(rows[0][1])) if rows else (None, None)


RepositoryFactory = Callable[[PostgresSettings, InterfaceSpec, bool], ExecutionRepository]
SourceFactory = Callable[[SourceSettings], SourceAdapter]
CdmFactory = Callable[[PostgresSettings], CdmRepository]
CheckpointReader = Callable[[PostgresSettings, str], datetime | None]


def _checkpoint(settings: PostgresSettings, interface: str) -> datetime | None:
    with (
        closing(
            _connect(settings, ErrorKind.INGEST_CONNECT, "control_checkpoint", readonly=True)
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT last_window_end FROM sync_ops.sync_checkpoint WHERE interface_name=%s",
            (interface,),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    value = row[0]
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ControlError("checkpoint_invalid", "pipeline_checkpoint_shape", 409)
    return value


def _full_cache_unit_matches(request: dict[str, Any], unit: dict[str, Any]) -> bool:
    try:
        day = date.fromisoformat(request["start_date"]).isoformat()
    except (TypeError, ValueError, KeyError):
        return False
    return (
        day == request["start_date"] == request.get("end_date") == unit.get("source_date")
        and unit.get("phase") in {"extract", "publish"}
        and request.get("units") == dated_units(sorted(request["interfaces"]), [day], True)
    )


class PipelineExecutor:
    def __init__(
        self,
        catalog: ProfileCatalog,
        bindings: Mapping[str, PipelineBinding],
        *,
        source_factory: SourceFactory | None = None,
        repository_factory: RepositoryFactory = CorrelatedRepository,
        cdm_factory: CdmFactory = PostgresCdmRepository,
        checkpoint_reader: CheckpointReader = _checkpoint,
    ) -> None:
        self.catalog, self.bindings = catalog, bindings
        self.source_factory, self.repository_factory = source_factory, repository_factory
        self.cdm_factory, self.checkpoint_reader = cdm_factory, checkpoint_reader

    def execution_identity(self, job: dict[str, Any]) -> str:
        """冻结数据面与合同身份；摘要不含密码、秘密文件路径或患者内容。"""
        profile = str(job["request"]["profile"])
        # 每日任务与手工试点共用 Clinical 数据面，任务类型和执行计划仍分别锁定。
        daily = profile == "clinical_daily_supplement"
        binding = self.bindings.get("clinical_primary_pilot" if daily else profile)
        if binding is None:
            raise ControlError("configuration_error", "pipeline_binding", 503)

        def identity(value: Any, names: tuple[str, ...]) -> list[Any] | None:
            return [getattr(value, name) for name in names] if value is not None else None

        if daily or profile == "clinical_primary_pilot":
            pg = ("host", "port", "database", "user")
            document = {
                "version": "clinical-binding-v1",
                "profile": profile,
                "source": identity(binding.source, pg),
                "ingest": identity(binding.ingest, pg),
                "cdm": identity(binding.cdm, pg),
                "plan": binding.plan_hash,
                "contracts": {name: asdict(c) for name, c in binding.contracts.items()},
            }
            if daily:
                files = self.bindings.get("daily_dual")
                if files is None:
                    raise ControlError("configuration_error", "daily_dual_binding_disabled", 503)
                document["policy"] = identity(files, (
                    "four_documents", "discharge_roster", "scan_from_day", "late_four_from_day",
                    "rx_from_day", "rx_source_user", "rx_approval_ref", "senior_approval_ref",
                    "serial_from_day", "serial_approval_ref",
                ))
                document["evidence"] = job["request"]["daily_dual_evidence"]
        else:
            document = {
                "version": "binding-exact-temporal-v1",
                "profile": profile,
                "source": identity(binding.source, ("adapter", "host", "port", "namespace", "user")),
                "ingest": identity(binding.ingest, ("host", "port", "database", "user")),
                "cdm": identity(binding.cdm, ("host", "port", "database", "user")),
                "initial": str(binding.initial_incremental_start),
                "contracts": [
                    asdict(self.catalog.resolve_spec(profile, name))
                    for name in sorted(job["request"]["interfaces"])
                ],
            }
        return (
            "v1:"
            + hashlib.sha256(
                json.dumps(document, sort_keys=True, default=str, separators=(",", ":")).encode()
            ).hexdigest()
        )

    def validate_partial_day(self, job: dict[str, Any]) -> list[dict[str, Any]]:
        from medqc_ingest.control.cache_day_scope import partial_units

        request = job["request"]
        units = partial_units(request)
        if (
            job.get("source") != "schedule"
            or not self.catalog.get("accepted_manual").full_cache_schedule
            or request.get("units") != units
        ):
            raise ControlError("invalid_job_request", "pipeline_partial_day_scope")
        self.catalog.validate("accepted_manual", request["interfaces"], "replay", "schedule")
        return units

    def verify_partial_day(self, job: dict[str, Any], persisted: list[dict[str, Any]]) -> None:
        from medqc_ingest.control.cache_day_proof import verify_cache_day

        expected = self.validate_partial_day(job)
        actual = [
            {key: unit.get(key) for key in ("interface_name", "source_date", "phase")}
            for unit in persisted
        ]
        if actual != expected:
            raise ControlError("invalid_job_request", "partial_day_unit_scope")
        # 重试时只有本作业已尝试抽取的接口可能含自己的批次，其余缺项仍须查重。
        attempted = {
            u["interface_name"]
            for u in persisted
            if u["phase"] == "extract" and u.get("execution_attempts", 0) > 0
        }
        request = job["request"]
        try:
            verify_cache_day(
                self.bindings["accepted_manual"],
                date.fromisoformat(request["start_date"]),
                request["reused_cache"],
                approved_interfaces=request["interfaces"],
                attempted_interfaces=attempted,
            )
        except IngestError as error:
            raise ControlError("partial_day_unconfirmed", error.location) from None
        except Exception:
            raise ControlError(
                "partial_day_unconfirmed", "partial_day_receipt_unconfirmed"
            ) from None

    def execute(self, job: dict[str, Any], unit: dict[str, Any]) -> dict[str, Any]:
        request = job["request"]
        profile_id, interface = str(request["profile"]), str(unit["interface_name"])
        mode = str(request["mode"])
        origin = str(job.get("source", "manual"))
        if "reused_cache" in request:
            current = {key: unit.get(key) for key in ("interface_name", "source_date", "phase")}
            if current not in self.validate_partial_day(job):
                raise ControlError("invalid_job_request", "pipeline_partial_day_scope")
        elif profile_id == "clinical_daily_supplement":
            from medqc_ingest.control.daily_followup import execute_daily

            return execute_daily(
                job, self.bindings.get("daily_dual"), self.bindings.get("clinical_primary_pilot")
            )
        elif origin == "schedule" and profile_id == "accepted_manual":
            from .diagnosis_followup import internal, PREFIX

            follow = job.get("actor_id", "").startswith(PREFIX) and internal(
                job, self.catalog, self.execution_identity(job)
            )
            interfaces = request.get("interfaces")
            profile = self.catalog.get(profile_id)
            if (
                request.get("plan_version") != 2
                or request.get("publish") is not True
                or mode != "replay"
                or not isinstance(interfaces, list)
                or not all(isinstance(name, str) for name in interfaces)
                or interface not in interfaces
                or (not follow and not profile.is_cache_schedule_scope(interfaces))
                or profile.full_cache_schedule
                and not _full_cache_unit_matches(request, unit)
            ):
                raise ControlError("invalid_job_request", "pipeline_daily_cache_schedule_scope")
            if not follow:
                self.catalog.validate(profile_id, interfaces, mode, origin)
        else:
            self.catalog.validate(profile_id, [interface], mode, origin)
        if profile_id == "clinical_primary_pilot":
            from medqc_ingest.control.primary_pilot import execute_pilot

            return execute_pilot(self.catalog, self.bindings.get(profile_id), job, unit)
        spec = self.catalog.resolve_spec(profile_id, interface)
        binding = self.bindings.get(profile_id)
        if binding is None or binding.chunk_size <= 0:
            raise ControlError("configuration_error", "pipeline_binding", 503)
        cohort = None
        scope = {}
        if "cohort_id" in request or "cohort_sha256" in request:
            if (
                profile_id != "accepted_manual"
                or job.get("source", "manual") != "manual"
                or mode not in {"dry", "replay", "publish_only"}
                or binding.cohort_directory is None
            ):
                raise ControlError("configuration_error", "pipeline_cohort_not_enabled")
            # 对名单任务再锁定独立数据面；不能把API参数或本机配置指向业务库。
            if (
                binding.ingest.host != "127.0.0.1"
                or binding.cdm.host != "127.0.0.1"
                or not re.fullmatch(
                    r"medqc_(?:sync_ingest|remaining_ingest_[0-9]{14}|ingest_takeover_[0-9]{14})",
                    binding.ingest.database,
                )
                or not re.fullmatch(
                    r"medqc_(?:sync_cdm|remaining_cdm_[0-9]{14}|cdm_takeover_[0-9]{14})",
                    binding.cdm.database,
                )
            ):
                raise ControlError("configuration_error", "pipeline_cohort_independent_databases")
            try:
                cohort = load_cohort(
                    binding.cohort_directory, request["cohort_id"], request["cohort_sha256"]
                )
                if mode != "publish_only":
                    cohort.check_window(request["start_date"], request["end_date"])
                if unit.get("phase") == "extract":
                    cohort.check_window(str(unit["source_date"]), str(unit["source_date"]))
            except (IngestError, KeyError, ValueError, TypeError, AttributeError):
                raise ControlError("configuration_error", "pipeline_cohort_invalid") from None
            scope = {
                "cohort_id": cohort.cohort_id,
                "cohort_sha256": cohort.sha256,
                "cohort_cases": len(cohort.members),
            }
            spec = replace(
                spec,
                evidence_version=spec.evidence_version
                + f";cohort:{cohort.cohort_id};sha256:{cohort.sha256}",
            )
        try:
            job_id = str(UUID(str(job["job_id"])))
            unit_id = str(UUID(str(unit["unit_id"])))
        except (ValueError, TypeError, AttributeError):
            raise ControlError("invalid_identity", "pipeline_job_unit_identity") from None
        spec = replace(
            spec,
            evidence_version=(
                spec.evidence_version + f";job:{job_id};unit:{unit_id};attempt:{uuid4()}"
            ),
        )
        phase = unit["phase"]
        if phase not in {"extract", "publish"}:
            raise ControlError("invalid_unit", "pipeline_phase")
        repository: ExecutionRepository | None = None
        try:
            versioned = job["request"].get("plan_version") == 2
            if (
                versioned
                and mode != "dry"
                and (not binding.delivery_revision or cohort is not None)
            ):
                raise ControlError("configuration_error", "pipeline_versioned_binding_required")
            if versioned and mode != "dry":
                from medqc_ingest.delivery import require_delivery_metadata

                require_delivery_metadata(binding.ingest, binding.cdm)
            if phase == "publish":
                from medqc_ingest.periop_cache_guard import INTERFACES as PERIOP_GUARDED

                if mode == "dry":
                    raise ControlError("invalid_unit", "pipeline_dry_publish")
                reverse_required = (
                    interface == "web.daily_course_record"
                    and self.bindings.get("daily_dual_reverse") is True
                )
                periop_reverse = interface in PERIOP_GUARDED and (
                    self.bindings.get("periop_dual_reverse") is True
                    or getattr(self.bindings.get("daily_dual"), "four_documents", False)
                )
                if (reverse_required or periop_reverse) and not versioned:
                    raise ControlError("configuration_error", "daily_cache_guard_requires_v2")
                repository = self.repository_factory(binding.ingest, spec, profile_id == "periop13")
                if versioned:
                    from medqc_ingest.delivery import VersionedPublishService

                    versioned_target = self.cdm_factory(binding.cdm)
                    if not isinstance(repository, PostgresIngestRepository) or not isinstance(
                        versioned_target, PostgresCdmRepository
                    ):
                        raise ControlError("configuration_error", "pipeline_delivery_adapter")
                    daily_contract = None
                    if interface == "web.daily_course_record" and (
                        "daily_dual" in self.bindings or reverse_required
                    ):
                        daily_contract = self.bindings["clinical_primary_pilot"].contracts[
                            "daily_course_record"
                        ]
                    from time import monotonic

                    started = monotonic()
                    publication = VersionedPublishService(
                        repository,
                        versioned_target,
                        binding.chunk_size,
                        revision=binding.delivery_revision or "",
                        daily_clinical_contract=daily_contract,
                        require_daily_cache_guard=reverse_required,
                        require_periop_cache_guard=periop_reverse,
                    ).run(
                        spec,
                        source_date=date.fromisoformat(unit["source_date"])
                        if unit["source_date"]
                        else None,
                        batch_ids=job.get("_dependency_batches"),
                        operation_id=unit_id,
                    )
                    return safe_result(
                        {
                            **({"counts": publication.diagnosis_counts,
                                "elapsed_ms": int((monotonic() - started) * 1000),
                                "source_limited": bool(publication.diagnosis_counts["review_rows"])}
                               if getattr(publication, "diagnosis_counts", None) else {}),
                            "publish_batch_id": publication.publish_batch_id,
                            "selected": publication.selected,
                            "written": publication.written,
                            "confirmed_after_recovery": publication.confirmed_after_recovery,
                            "schema_hash": publication.schema_hash,
                        }
                    )
                published = PublishService(
                    repository,
                    self.cdm_factory(binding.cdm),
                    binding.chunk_size,
                    **({"selector": cohort.matches} if cohort is not None else {}),
                ).run(spec)
                return safe_result(
                    {
                        "publish_batch_id": published.publish_batch_id,
                        "selected": published.selected,
                        "written": published.written,
                        "schema_hash": published.schema_hash,
                        **(
                            {
                                **scope,
                                "rows_excluded": published.rows_excluded,
                                "rows_scanned": published.selected + published.rows_excluded,
                            }
                            if cohort is not None
                            else {}
                        ),
                    }
                )
            if mode == "publish_only" or binding.source is None:
                raise ControlError("configuration_error", "pipeline_source_required")
            start, end = explicit_window(str(unit["source_date"]))
            day = start.date()
            if mode == "incremental":
                prior = self.checkpoint_reader(binding.ingest, interface)
                if (prior is None and binding.initial_incremental_start != day) or (
                    prior is not None and prior != start
                ):
                    raise ControlError("checkpoint_gap", "pipeline_incremental_continuity", 409)
            run_mode = RunMode(mode)
            if run_mode is not RunMode.DRY:
                repository = self.repository_factory(binding.ingest, spec, profile_id == "periop13")
            if (versioned and profile_id == "accepted_manual" and mode == "replay"
                    and isinstance(repository, PostgresIngestRepository)):
                from medqc_ingest.supply_versions import REVIEW_INTERFACES

                repository.review_enabled = interface in REVIEW_INTERFACES
            source_settings = binding.source

            def source() -> SourceAdapter:
                if self.source_factory is not None:
                    return self.source_factory(source_settings)
                if profile_id == "periop13":
                    if source_settings.adapter != "odbc":
                        raise ControlError("configuration_error", "pipeline_periop_odbc")
                    strict = StrictLiveSource(source_settings)
                    strict.inner = BoundedOdbcSource(
                        source_settings, binding.statement_timeout_seconds
                    )
                    return strict
                if source_settings.adapter == "odbc":
                    return BoundedOdbcSource(source_settings, binding.statement_timeout_seconds)
                return create_source_adapter(source_settings)

            result = ExtractService(
                source,
                repository,
                binding.chunk_size,
                preview_review=versioned and profile_id == "accepted_manual" and cohort is None,
                **({"selector": cohort.matches} if cohort is not None else {}),
            ).run(spec, day.isoformat(), run_mode, start, end)
            return safe_result(
                {
                    "batch_id": result.batch_id,
                    "counts": result.counts,
                    "checkpoint_state": result.checkpoint_state,
                    "schema_hash": result.schema_hash,
                    **(
                        {
                            **scope,
                            "rows_scanned": result.rows_scanned,
                            "rows_excluded": result.rows_excluded,
                        }
                        if cohort is not None
                        else {}
                    ),
                }
            )
        except IngestError as error:
            self._handle_ingest_error(error, repository, spec, profile_id, unit, str(phase))
            raise AssertionError("unreachable") from None
        except ControlError:
            raise
        except Exception:
            # 包括驱动清理在提交后抛错：不能把“没拿到正常返回”当成未提交。
            raise UnitFailure(
                "pipeline_failed",
                "pipeline_unexpected",
                result={"code": "execution_failed", "location": "pipeline_unexpected"},
                recovery_required=repository is not None,
            ) from None

    def _handle_ingest_error(
        self,
        error: IngestError,
        repository: ExecutionRepository | None,
        spec: InterfaceSpec,
        profile_id: str,
        unit: dict[str, Any],
        phase: str,
    ) -> None:
        result: dict[str, Any] = {"error_kind": error.kind, "error_location": error.location}
        from medqc_ingest.adapters.cache import JdbcFailure

        current: BaseException | None = error
        if isinstance(error, JdbcFailure):
            result.update(error.diagnostic)
            current = None
        visited: set[int] = set()
        while current is not None and id(current) not in visited:
            visited.add(id(current))
            code = getattr(current, "pgcode", None)
            if not isinstance(code, str) and current.args:
                code = current.args[0]
            if isinstance(code, str) and re.fullmatch(r"[0-9A-Z]{5}", code):
                result["sqlstate"] = code
                break
            current = current.__cause__ or current.__context__
        remote_status: str | None = None
        correlation_unknown = False
        if repository is not None and error.location != "ingest_control_connect":
            try:
                batch_id, remote_status = repository.failure_identity(
                    spec.name, spec.evidence_version, phase
                )
                if batch_id is not None:
                    result["batch_id" if phase == "extract" else "publish_batch_id"] = batch_id
            except Exception:
                correlation_unknown = True
        uncertain = (
            correlation_unknown
            or error.location
            in {
                "start_batch",
                "start_publish",
                "commit_data",
                "mark_batch_succeeded",
                "commit_cdm",
                "commit_publish_lineage",
                "mark_publish_succeeded",
            }
            or remote_status == "running"
        )
        if not uncertain and phase == "extract" and profile_id == "periop13":
            item = self.catalog.source_contract(profile_id, spec.name)
            if item is not None and known_vendor_failure(error, item, str(unit["source_date"])):
                raise SourceLimited(
                    "pipeline_known_vendor_failure", dict(result, sqlstate="HY000", native=400)
                ) from None
        raise UnitFailure(
            "pipeline_failed",
            "pipeline_execute",
            result=safe_result(result),
            recovery_required=uncertain,
        ) from None
