"""两例四类周期观察适配；复用控制任务、版本发布及原checkpoint，默认关闭。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid5

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import (
    ClinicalScope,
    clinical_source_database,
    publish_clinical,
    require,
)
from medqc_ingest.clinical_primary import KINDS
from medqc_ingest.config import PassfilePostgresSettings, source_zone
from medqc_ingest.control.runner import UnitFailure, safe_result
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.domain import IngestError
from medqc_ingest.primary_cli import load_plan
from medqc_ingest.repositories.postgres import PostgresIngestRepository

PROFILE = "clinical_primary_pilot"
_source_factory = None  # 仅合成测试注入；运行配置不能替换源适配器。
_publish = publish_clinical


@dataclass(frozen=True)
class PilotBinding:
    enabled: bool
    plan_hash: str
    contracts: dict[str, Any]
    policies: tuple[Any, ...]
    source: Any
    ingest: Any
    cdm: Any
    row_cap: int = 299

    def validate(self) -> None:
        require(self.enabled is True, "clinical_pilot_disabled")
        require(set(self.contracts) == set(KINDS), "clinical_pilot_contracts")
        require(
            len(self.policies) == 2 and len({p.case_id for p in self.policies}) == 2,
            "clinical_pilot_two_cases",
        )
        require(type(self.row_cap) is int and 1 <= self.row_cap <= 299, "clinical_pilot_row_cap")
        cases = []
        for p in self.policies:
            p.validate()
            native = [tuple(k[1:]) for k in p.native_cases if k[0] == "clinical"]
            require(len(native) == 1, "clinical_pilot_native_case")
            cases.extend(native)
        require(len(set(cases)) == 2, "clinical_pilot_distinct_cases")
        for kind, c in self.contracts.items():
            require(
                c.table == kind and getattr(c, "lifecycle_mode", None) == "record-hold-v1",
                "clinical_pilot_record_hold_contract",
            )
        clinical_source_database(self.source)


def load_binding(value: Any, *, isolated_port: int | None = None) -> PilotBinding:
    from medqc_ingest.control.runtime import _file, _object, _postgres, _require

    v = _object(
        value,
        {"enabled", "plan_file", "plan_sha256", "clinical_source", "ingest", "cdm", "row_cap"},
        "clinical_pilot_binding",
    )
    enabled = v.get("enabled", False)
    _require(type(enabled) is bool, "clinical_pilot_enabled")
    # 禁用binding不读取计划或凭据，服务原通道可照常启动。
    if not enabled:
        return PilotBinding(False, "", {}, (), None, None, None)
    cs, policies = load_plan(_file(v.get("plan_file"), "clinical_pilot_plan"), v.get("plan_sha256"))
    source = _object(
        v.get("clinical_source"),
        {"host", "port", "database", "user", "passfile"},
        "clinical_pilot_source",
    )
    _require(
        isinstance(source.get("host"), str)
        and bool(source["host"])
        and type(source.get("port")) is int
        and 0 < source["port"] < 65536
        and isinstance(source.get("user"), str)
        and bool(source["user"]),
        "clinical_pilot_source_identity",
    )
    if isolated_port is not None:
        _require(
            source["host"] == "127.0.0.1" and source["port"] == isolated_port
            and isinstance(source.get("database"), str) and source["database"] != "clinical_data",
            "runtime_isolated_clinical_source",
        )
    pg = PassfilePostgresSettings(
        source["host"],
        source["port"],
        source.get("database"),
        source["user"],
        _file(source.get("passfile"), "clinical_pilot_source_passfile"),
    )
    result = PilotBinding(
        True,
        v["plan_sha256"],
        cs,
        tuple(policies),
        pg,
        _postgres(v.get("ingest"), control=False, isolated_port=isolated_port),
        _postgres(v.get("cdm"), control=False, isolated_port=isolated_port),
        v.get("row_cap", 299),
    )
    result.validate()
    _require(
        result.ingest.database != result.cdm.database
        and "ingest" in result.ingest.database
        and "cdm" in result.cdm.database,
        "runtime_distinct_data_targets",
    )
    if isolated_port is not None:
        _require(
            result.ingest.database.removeprefix("delivery_ingest_")
            == result.cdm.database.removeprefix("delivery_cdm_"),
            "runtime_isolated_target_pair",
        )
    return result


def _scope(b: PilotBinding, kind: str, day: date) -> ClinicalScope:
    cases = tuple(tuple(k[1:]) for p in b.policies for k in p.native_cases if k[0] == "clinical")
    return ClinicalScope(
        cases,
        day,
        b.contracts[kind].digest,
        "PILOT_CYCLE:" + b.plan_hash[:32],
        True,
        b.row_cap,
        (b.source.host, b.source.port, b.source.database),
    )


def _execution(job_id: str, interface: str, day: date, plan_hash: str) -> str:
    return str(uuid5(UUID(job_id), interface + ":" + day.isoformat() + ":" + plan_hash))


def _batch(b: PilotBinding, execution: str, scope: ClinicalScope) -> int:
    with closing(_transaction(b.ingest, readonly=True)) as c, c.cursor() as q:
        q.execute(
            "SELECT e.scope_hash,e.active_batch_id,s.status,x.fully_read "
            "FROM sync_ops.clinical_execution e "
            "JOIN sync_ops.sync_batch s ON s.batch_id=e.active_batch_id "
            "JOIN sync_ops.clinical_capture x ON x.batch_id=s.batch_id WHERE e.execution_id=%s",
            (execution,),
        )
        r = q.fetchone()
        require(
            r is not None and r[0] == scope.digest and r[2:] == ("succeeded", True),
            "clinical_pilot_capture_dependency",
        )
        return r[1]


def _poll(b: PilotBinding, p: Any) -> dict[str, Any]:
    return primary_store.poll(b.ingest, b.cdm, p, b.contracts)


def _readback(b: PilotBinding, p: Any, expected: dict[str, Any]) -> None:
    with closing(_transaction(b.cdm, readonly=True)) as c:
        require(
            primary_store.read_in_transaction(c, p, b.contracts) == expected,
            "clinical_pilot_readback_mismatch",
        )
        c.rollback()


def _advance(b: PilotBinding, interface: str, day: date, batch: int) -> bool:
    start = datetime.combine(day, time.min, source_zone("Asia/Shanghai"))
    repo = PostgresIngestRepository(b.ingest)
    try:
        repo.begin_data()
        advanced = repo.advance_checkpoint(interface, start, start + timedelta(days=1), batch)
        repo.commit_data()
        return advanced
    finally:
        repo.close()


def execute_pilot(
    catalog: Any, binding: Any, job: dict[str, Any], unit: dict[str, Any]
) -> dict[str, Any]:
    require(isinstance(binding, PilotBinding), "clinical_pilot_binding_required")
    b = binding
    b.validate()
    req = job["request"]
    profile = catalog.get(PROFILE)
    require(
        req.get("primary_plan_hash") == b.plan_hash == profile.projection_revision,
        "clinical_pilot_plan_changed",
    )
    require(
        req.get("mode") == "replay"
        and req.get("publish") is True
        and req.get("plan_version", 1) == 1
        and req.get("start_date") == req.get("end_date")
        and set(req["interfaces"]) == {c.spec.name for c in b.contracts.values()},
        "clinical_pilot_scope_changed",
    )
    interface = unit["interface_name"]
    kind = next((k for k, c in b.contracts.items() if c.spec.name == interface), None)
    require(kind is not None and unit["phase"] in {"extract", "publish"}, "clinical_pilot_unit")
    day = date.fromisoformat(req["start_date"])
    require(
        unit.get("source_date") == (day.isoformat() if unit["phase"] == "extract" else None),
        "clinical_pilot_unit_date",
    )
    scope = _scope(b, kind, day)
    contract = b.contracts[kind]
    execution = _execution(str(job["job_id"]), interface, day, b.plan_hash)
    operation = str(UUID(str(unit["unit_id"])))
    # 当前持久policy必须匹配固定计划；旧排队任务不能切换新病例或新准入。
    with closing(_transaction(b.cdm, readonly=True)) as c, c.cursor() as q:
        for p in b.policies:
            primary_store._registered(q, p)
    stage = "extract" if unit["phase"] == "extract" else "publish"
    try:
        if stage == "extract":
            result = primary_store.extract(
                b.source,
                b.ingest,
                b.cdm,
                contract,
                scope,
                execution_id=execution,
                source_factory=(lambda audit: _source_factory(contract, scope, audit))
                if _source_factory
                else None,
            )
            return safe_result(
                {
                    "batch_id": result.batch_id,
                    "counts": result.counts,
                    "schema_hash": result.schema_hash,
                    "checkpoint_state": "held",
                }
            )
        batch = _batch(b, execution, scope)
        result = _publish(b.ingest, b.cdm, contract, scope, batch, operation)
        stage = "selection"
        for p in b.policies:
            manifest = _poll(b, p)
            _readback(b, p, manifest)
        stage = "checkpoint"
        advanced = _advance(b, interface, day, batch)
        return safe_result(
            {
                "publish_batch_id": result.publish_batch_id,
                "selected": result.selected,
                "written": result.written,
                "confirmed_after_recovery": result.confirmed_after_recovery,
                "schema_hash": result.schema_hash,
                "checkpoint_state": "advanced" if advanced else "held",
            }
        )
    except IngestError as error:
        uncertain = error.location in {
            "commit_data",
            "commit_cdm",
            "mark_batch_succeeded",
            "mark_publish_succeeded",
            "clinical_execution_running_unconfirmed",
        } or stage in {"selection", "checkpoint"}
        result = {"error_kind": error.kind, "error_location": error.location}
        cause = error.__cause__
        state = getattr(cause, "pgcode", None)
        if isinstance(state, str):
            result["sqlstate"] = state
        raise UnitFailure(
            error.kind, error.location, result=result, recovery_required=uncertain
        ) from None
    except Exception:
        raise UnitFailure(
            "pipeline_failed",
            "clinical_pilot_unexpected",
            result={"code": "pipeline_failed", "location": "clinical_pilot_unexpected"},
            recovery_required=True,
        ) from None
