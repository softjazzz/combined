"""控制仓储的确定性状态机；内存实现供测试，PG实现复用同一受控转换。"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re
import threading
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from medqc_ingest.config import source_zone
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.senior_counts import CONSULT_COUNTS, SENIOR_COUNTS
from medqc_ingest.diagnosis import COUNTS as DIAG_COUNTS
from medqc_ingest.supply_versions import ORDER_REVIEWS, REVIEW_COUNTS

ACTIVE = frozenset({"running", "recovery_required"})
FINISHED = frozenset({"succeeded", "completed_with_source_limitations", "failed", "cancelled"})
UNIT_DONE = frozenset({"succeeded", "source_limited"})
UNIT_FINAL = UNIT_DONE | {"failed", "cancelled"}
SAFE_RESULT = frozenset(
    {
        "counts",
        "batch_id",
        "publish_batch_id",
        "checkpoint_state",
        "source_limited",
        "selected",
        "written",
        "schema_hash",
        "error_kind",
        "error_location",
        "code",
        "location",
        "sqlstate",
        "native",
        "jdbc_exception",
        "elapsed_ms",
        "stage",
        "fresh_read",
        "cohort_id",
        "cohort_sha256",
        "cohort_cases",
        "rows_scanned",
        "rows_excluded",
        "category",
        "retry_policy",
        "failure_scope",
        "confirmed_after_recovery",
    }
)


def canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def utc(value: str | datetime) -> datetime:
    try:
        if isinstance(value, str):
            # PG JSON时间会省略微秒尾零；Python3.10的fromisoformat仅接受固定小数位。
            value = re.sub(
                r"\.([0-9]{1,6})(?=[+-][0-9]{2}:[0-9]{2}$|$)",
                lambda match: "." + match[1].ljust(6, "0"),
                value.replace("Z", "+00:00"),
            )
        result = (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            if isinstance(value, str)
            else value
        )
    except (ValueError, TypeError):
        raise ControlError("invalid_time", "control.time", 400) from None
    if not isinstance(result, datetime):
        raise ControlError("invalid_time", "control.time", 400)
    if result.tzinfo is None:
        raise ControlError("invalid_time", "control.time", 400)
    return result.astimezone(timezone.utc)


def iso(value: datetime) -> str:
    return utc(value).isoformat()


def label(value: str, location: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 200
        or any(ord(c) < 32 for c in value)
    ):
        raise ControlError("invalid_metadata", location, 400)
    return value


def version_number(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ControlError("invalid_version", "control.schedule_version", 400)


def _day_in_request(job: dict[str, Any], day: str, midnight: datetime) -> bool:
    request = job["request"]
    start, end = request.get("start_date"), request.get("end_date")
    if isinstance(start, str) and isinstance(end, str) and start and end:
        return start <= day <= end
    # 未限定日期的发布不能影响在它结束之后才开始的上海业务日。
    return (
        job["status"] not in FINISHED
        or not job.get("updated_at")
        or utc(job["updated_at"]) >= midnight
    )


def _day_proof(
    job: dict[str, Any], units: list[dict[str, Any]], name: str, day: str
) -> dict[str, Any]:
    from medqc_ingest.control.cache_day_proof import valid_cache_dependency

    request = job["request"]
    invalid = ControlError("partial_day_unconfirmed", "control.partial_day_receipt", 409)
    if (
        job["status"] not in {"succeeded", "completed_with_source_limitations"}
        or request.get("profile") not in {"accepted_manual", "core13", "periop13"}
        or request.get("plan_version") != 2
        or request.get("mode") != "replay"
        or request.get("publish") is not True
        or "cohort_id" in request
        or "cohort_sha256" in request
        or not request.get("start_date")
        or not (request["start_date"] <= day <= request.get("end_date", ""))
        or name not in request["interfaces"]
        or len(units) != 2
    ):
        raise invalid
    extract, publish = sorted(units, key=lambda u: u["sequence"])
    phases = [
        u["phase"]
        for u in request["units"]
        if u["interface_name"] == name and u["source_date"] in {day, None}
    ]
    if (
        phases != ["extract", "publish"]
        or [extract["phase"], publish["phase"]] != phases
        or any(u["status"] != "succeeded" or u["source_date"] != day for u in units)
    ):
        raise invalid
    publication = publish["result"]
    receipt = publication.get("publish_batch_id")
    proof = {
        "batch": extract["result"].get("batch_id"),
        "operation": publish["unit_id"],
        "selected": publication.get("selected"),
        "written": publication.get("written"),
    }
    if type(receipt) is not int or receipt <= 0 or not valid_cache_dependency(proof):
        raise invalid
    return proof


def safe_result(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or set(value) - SAFE_RESULT:
        raise ControlError("unsafe_result", "control.result", 400)
    result = dict(value)
    for key, item in result.items():
        if key == "counts":
            if not isinstance(item, dict) or set(item) - {
                *SENIOR_COUNTS, *CONSULT_COUNTS, "rx_items", "rx_pending", "rx_missing_binding", "rx_withdrawn", "rx_excluded",
                "fetched",
                "inserted",
                "updated",
                "unchanged",
                "canonical",
                "duplicate_observations",
                "daily_empty_batches",
                "daily_duplicates",
                "daily_conflicts",
                "daily_cache_conflicts",
                "daily_binding_conflicts",
                "daily_binding_missing",
                "daily_withdrawn",
                *ORDER_REVIEWS, *REVIEW_COUNTS, *DIAG_COUNTS,
                "daily_excluded",
                "daily_pending_review",
                "periop_conflicts",
                "periop_pending_review",
                "periop_withdrawn",
                "catalog_roster",
                "mr_roster",
                "discharge_supplement_roster",
                "catalog_covered",
                "catalog_receipt_covered",
                "catalog_admission_receipt",
                "catalog_discharge_receipt",
                "catalog_covered_without_receipt",
                "catalog_missing_no_batch_member",
                "catalog_missing_target",
            }:
                raise ControlError("unsafe_result", "control.result_counts", 400)
            if any(type(n) is not int or n < 0 for n in item.values()):
                raise ControlError("unsafe_result", "control.result_counts", 400)
        elif key in {
            "batch_id",
            "publish_batch_id",
            "selected",
            "written",
            "cohort_cases",
            "rows_scanned",
            "rows_excluded",
            "confirmed_after_recovery",
            "elapsed_ms",
        }:
            if item is not None and (type(item) is not int or item < 0):
                raise ControlError("unsafe_result", "control.result_number", 400)
        elif key in {"source_limited", "fresh_read"}:
            if type(item) is not bool:
                raise ControlError("unsafe_result", "control.result_flag", 400)
        elif key == "native":
            if item is not None and (type(item) is not int or abs(item) > 999999):
                raise ControlError("unsafe_result", "control.result_native", 400)
        elif key == "stage":
            if item not in {"extract", "publish"}:
                raise ControlError("unsafe_result", "control.result_stage", 400)
        elif key == "checkpoint_state":
            if item not in {"held", "advanced", "n/a", "n/a (dry)"}:
                raise ControlError("unsafe_result", "control.result_checkpoint", 400)
        elif key == "schema_hash":
            if not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item):
                raise ControlError("unsafe_result", "control.result_hash", 400)
        elif item is not None and (
            not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}", item)
        ):
            raise ControlError("unsafe_result", "control.result_code", 400)
    return copy.deepcopy(result)


def request_copy(request: dict[str, Any]) -> dict[str, Any]:
    if "reused_cache" in request:
        from medqc_ingest.control.cache_day_scope import partial_units

        if request.get("units") != partial_units(request):
            raise ControlError("invalid_request", "control.repository_partial_day_scope")
        return dict(json.loads(canonical(request)))
    allowed = {
        "profile",
        "interfaces",
        "mode",
        "start_date",
        "end_date",
        "publish",
        "units",
        "cohort_id",
        "cohort_sha256",
        "plan_version",
        "primary_plan_hash",
        "daily_dual_evidence",
    }
    if type(request.get("plan_version", 1)) is not int or request.get("plan_version", 1) not in {
        1,
        2,
    }:
        raise ControlError("invalid_request", "control.repository_plan_version", 400)
    if (
        set(request) - allowed
        or not isinstance(request.get("units"), list)
        or not 1 <= len(request["units"]) <= (1024 if request.get("plan_version") == 2 else 256)
    ):
        raise ControlError("invalid_request", "control.repository_request", 400)
    if request.get("profile") == "clinical_daily_supplement" or "daily_dual_evidence" in request:
        from medqc_ingest.control.daily_followup import validate_request

        validate_request(request)
        if set(request) != allowed - {"cohort_id", "cohort_sha256", "primary_plan_hash"}:
            raise ControlError("invalid_request", "daily_dual_job_fields", 400)
        return dict(json.loads(canonical(request)))
    pilot = request.get("profile") == "clinical_primary_pilot"
    if pilot or "primary_plan_hash" in request:
        from medqc_ingest.record_lifecycle import record_contracts

        expected = {c.spec.name for c in record_contracts().values()}
        if (
            not pilot
            or not isinstance(request.get("primary_plan_hash"), str)
            or re.fullmatch(r"[a-f0-9]{64}", request["primary_plan_hash"]) is None
            or not isinstance(request.get("interfaces"), list)
            or not all(isinstance(v, str) for v in request["interfaces"])
            or set(request.get("interfaces", [])) != expected
            or request.get("mode") != "replay"
            or request.get("publish") is not True
            or request.get("start_date") != request.get("end_date")
            or request.get("plan_version", 1) != 1
        ):
            raise ControlError("invalid_request", "control.repository_primary_plan", 400)
    if "cohort_id" in request or "cohort_sha256" in request:
        try:
            valid = (
                str(UUID(request["cohort_id"])) == request["cohort_id"]
                and re.fullmatch(r"[a-f0-9]{64}", request["cohort_sha256"]) is not None
                and request["profile"] == "accepted_manual"
                and request["mode"] in {"dry", "replay", "publish_only"}
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise ControlError("invalid_request", "control.repository_cohort_reference", 400)
    if (
        not isinstance(request.get("profile"), str)
        or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", request["profile"]) is None
        or not isinstance(request.get("interfaces"), list)
        or not request["interfaces"]
        or any(
            not isinstance(v, str)
            or re.fullmatch(r"clinical\.public\.[a-z_]{1,80}" if pilot else r"web\.[a-z_]{1,80}", v)
            is None
            for v in request["interfaces"]
        )
        or request.get("mode") not in {"dry", "replay", "incremental", "publish_only"}
        or type(request.get("publish")) is not bool
    ):
        raise ControlError("invalid_request", "control.repository_metadata", 400)
    for item in request["units"]:
        if not isinstance(item, dict) or set(item) != {"interface_name", "source_date", "phase"}:
            raise ControlError("invalid_request", "control.repository_units", 400)
        if item["phase"] not in {"extract", "publish"}:
            raise ControlError("invalid_request", "control.repository_units", 400)
        if item["interface_name"] not in request["interfaces"]:
            raise ControlError("invalid_request", "control.repository_units", 400)
        if item["phase"] == "extract":
            try:
                parsed = date.fromisoformat(item["source_date"])
            except (ValueError, TypeError):
                raise ControlError("invalid_request", "control.repository_units", 400) from None
            if parsed.isoformat() != item["source_date"]:
                raise ControlError("invalid_request", "control.repository_units", 400)
        elif item["source_date"] is not None and request.get("plan_version") != 2:
            raise ControlError("invalid_request", "control.repository_units", 400)
        elif item["source_date"] is not None:
            try:
                if date.fromisoformat(item["source_date"]).isoformat() != item["source_date"]:
                    raise ValueError
            except (ValueError, TypeError):
                raise ControlError("invalid_request", "control.repository_units", 400) from None
    # JSON往返既隔离调用方修改，也拒绝不可序列化/非有限数值。
    return dict(json.loads(canonical(request)))


class MemoryJobRepository:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.jobs: dict[str, dict[str, Any]] = {}
        self.job_units: dict[str, dict[str, Any]] = {}
        self.attempts: dict[str, dict[str, Any]] = {}
        self.schedules: dict[str, dict[str, Any]] = {}
        self.fires: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def _now(self) -> datetime:
        return utc(self.clock())

    def _event(
        self,
        kind: str,
        *,
        job_id: str | None = None,
        schedule_id: str | None = None,
        actor_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.events.append(
            {
                "event_id": str(uuid4()),
                "job_id": job_id,
                "schedule_id": schedule_id,
                "kind": kind,
                "actor_id": actor_id,
                "at": iso(self._now()),
                "details": copy.deepcopy(details or {}),
            }
        )

    def _job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.jobs:
            raise ControlError("not_found", "control.job", 404)
        return self.jobs[job_id]

    def _public(self, job: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(
            {
                k: v
                for k, v in job.items()
                if k
                not in {
                    "lease_token",
                    "request_hash",
                    "idempotency_key",
                }
            }
        )

    def submit(
        self, request: dict[str, Any], actor_id: str, idempotency_key: str, source: str = "manual"
    ) -> dict[str, Any]:
        request = request_copy(request)
        label(actor_id, "control.actor")
        label(idempotency_key, "control.idempotency_key")
        if source not in {"manual", "schedule"}:
            raise ControlError("invalid_source", "control.job_source", 400)
        if "cohort_id" in request and source != "manual":
            raise ControlError("invalid_source", "control.cohort_manual_only", 400)
        if source == "manual" and idempotency_key.startswith("schedule:"):
            raise ControlError("reserved_idempotency_key", "control.submit", 400)
        if "reused_cache" in request:
            day_key = re.fullmatch(
                r"schedule:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:day:(\d{4}-\d\d-\d\d)",
                idempotency_key,
            )
            if source != "schedule" or day_key is None or day_key[1] != request.get("start_date"):
                raise ControlError("invalid_source", "control.partial_day_submission", 400)
        digest = hashlib.sha256(canonical(request).encode()).hexdigest()
        with self._lock:
            if idempotency_key.startswith("schedule:diagnosis-followup:"):
                prefix, _, day = idempotency_key.rsplit(":", 2)
                for job in self.jobs.values():
                    other = job["idempotency_key"]
                    if (other.startswith(prefix + ":") and other.endswith(":" + day)
                            and (other != idempotency_key or job["actor_id"] != actor_id)):
                        raise ControlError("binding_mismatch", "diagnosis_followup_identity")
            existing = next(
                (j for j in self.jobs.values() if j["idempotency_key"] == idempotency_key), None
            )
            if existing is not None:
                if existing["request_hash"] != digest:
                    raise ControlError("idempotency_conflict", "control.submit", 409)
                return self._public(existing)
            now, job_id = iso(self._now()), str(uuid4())
            job = {
                "job_id": job_id,
                "request": request,
                "actor_id": actor_id,
                "source": source,
                "idempotency_key": idempotency_key,
                "request_hash": digest,
                "status": "queued",
                "cancel_requested": False,
                "created_at": now,
                "updated_at": now,
                "attempt_count": 0,
                "worker_id": None,
                "lease_token": None,
                "lease_expires_at": None,
                "counts": {},
                "error": {},
                "binding_identity": None,
                "next_retry_at": None,
                "retry_policy": None,
            }
            self.jobs[job_id] = job
            for number, spec in enumerate(request["units"]):
                unit_id = str(uuid4())
                self.job_units[unit_id] = {
                    "unit_id": unit_id,
                    "job_id": job_id,
                    "sequence": number,
                    **spec,
                    "status": "queued",
                    "result": {},
                    "updated_at": now,
                }
            self._event("submitted", job_id=job_id, actor_id=actor_id)
            return self._public(job)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._public(self.jobs[job_id]) if job_id in self.jobs else None

    def enqueue_discharge_roster(
        self, request: dict[str, Any], *, restored_policy: str | None = None
    ) -> dict[str, Any]:
        """同日既有作业判定与新任务入队共用提交锁。补旧日时只处理出院底册差集。"""
        from medqc_ingest.control.daily_followup import INTERFACE, binding_scope, validate_request

        request = copy.deepcopy(request)
        validate_request(request)
        plan = request["daily_dual_evidence"]
        day = request["start_date"]
        with self._lock:
            old_jobs = []
            for job in self.jobs.values():
                other = job["request"]
                old = other.get("daily_dual_evidence", {})
                if (
                    job["source"] == "schedule"
                    and other.get("start_date") == day
                    and other.get("interfaces") == [INTERFACE]
                    and old.get("four_documents")
                    and "roster_mode" not in old
                ):
                    old_jobs.append(job)
            if old_jobs and plan.get("late_four"):
                raise ControlError("discharge_roster_deferred", "late_legacy_scope", 409)
            for job in old_jobs:
                old = job["request"]["daily_dual_evidence"]
                units = self.units(job["job_id"])
                if (
                    job["status"] != "succeeded"
                    or len(units) != 1
                    or units[0]["status"] != "succeeded"
                ):
                    raise ControlError("discharge_roster_deferred", "legacy_job_unconfirmed", 409)
                old_policy = old.get("binding_policy_sha256")
                accepted_policies = (plan["binding_policy_sha256"], restored_policy)
                if not old_policy or old_policy not in accepted_policies:
                    raise ControlError("discharge_roster_deferred", "legacy_policy_changed", 409)
                if old["dependencies"].get("web.mr") != plan["dependencies"]["web.mr"]:
                    raise ControlError("discharge_roster_deferred", "legacy_mr_proof_changed", 409)
            plan["roster_mode"] = "discharge_only" if old_jobs else "mr_and_discharge"
            validate_request(request)
            if old_jobs:
                # 旧日纠漏只随发布证据变化再执行；午夜观察日滚动不能复制同一份纠漏作业。
                signature = [day, plan["binding_policy_sha256"], plan["dependencies"]]
                key = "discharge-delta:" + hashlib.sha256(canonical(signature).encode()).hexdigest()
                existing = next(
                    (j for j in self.jobs.values() if j["idempotency_key"] == key), None
                )
                if existing is not None:
                    return self._public(existing)
            else:
                key = "daily-dual:" + binding_scope(request)
            return self.submit(request, "scheduler", key, source="schedule")

    def partial_day_inventory(
        self, day: str, interfaces: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """逐接口核对最新实际执行。声明过工作但缺少单元时同样阻断。"""
        with self._lock:
            scope = set(interfaces)
            try:
                parsed = date.fromisoformat(day)
                if parsed.isoformat() != day:
                    raise ValueError
            except (TypeError, ValueError):
                raise ControlError("invalid_request", "control.partial_day_date", 400) from None
            midnight = datetime.combine(parsed, datetime.min.time(), source_zone("Asia/Shanghai"))
            matched: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
                lambda: defaultdict(list)
            )
            for unit in self.job_units.values():
                name = unit["interface_name"]
                if name in scope and unit["source_date"] in {day, None}:
                    matched[unit["job_id"]][name].append(unit)
            latest: dict[str, tuple[datetime, dict[str, Any], list[dict[str, Any]]]] = {}
            ties: set[str] = set()
            for job in self.jobs.values():
                request = job["request"]
                overlaps = _day_in_request(job, day, midnight)
                units_by_name = matched[job["job_id"]]
                if (
                    request.get("mode") == "dry"
                    and request.get("publish") is False
                    and all(u["phase"] == "extract" for u in request["units"])
                    and all(
                        u["phase"] == "extract" and u["result"].get("batch_id") is None
                        for units in units_by_name.values()
                        for u in units
                    )
                ):
                    continue
                intended = set(request["interfaces"]) - set(request.get("reused_cache", {}))
                names = (scope & intended if overlaps else set()) | units_by_name.keys()
                for name in names:
                    units = [u for u in units_by_name[name] if overlaps or u["source_date"] == day]
                    if not units and not (overlaps and name in intended):
                        continue
                    if job["status"] in {"queued", "running", "recovery_required"}:
                        raise ControlError("partial_day_busy", "control.partial_day_active", 409)
                    # 重试可能晚于更新建的作业。依据实际单元更新时间，平局须核对。
                    stamp = max([utc(job["created_at"]), *(utc(u["updated_at"]) for u in units)])
                    previous = latest.get(name)
                    if previous is None or stamp > previous[0]:
                        latest[name] = stamp, job, units
                        ties.discard(name)
                    elif stamp == previous[0]:
                        ties.add(name)
            if ties:
                raise ControlError("partial_day_unconfirmed", "control.partial_day_order", 409)
            return {
                name: _day_proof(job, units, name, day) for name, (_, job, units) in latest.items()
            }

    def _day_marker(self, schedule_id: str, day: str) -> dict[str, Any] | None:
        return next(
            (
                e
                for e in self.events
                if e["schedule_id"] == schedule_id
                and e["kind"] == "partial_day_recorded"
                and e["details"]["day"] == day
            ),
            None,
        )

    def partial_day_recorded(self, schedule_id: str, day: str) -> bool:
        with self._lock:
            return self._day_marker(schedule_id, day) is not None

    def enqueue_partial_day(
        self,
        schedule_id: str,
        version: int,
        day: str,
        request: dict[str, Any] | None,
        expect_proofs: dict[str, Any],
        *,
        fire_at: str | None = None,
        next_fire: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            schedule = self._schedule(schedule_id)
            if not schedule["enabled"] or schedule["version"] != version:
                raise ControlError("schedule_conflict", "control.partial_day_schedule", 409)
            if (fire_at is None) != (next_fire is None) or (
                next_fire is not None and fire_at is not None and utc(next_fire) <= utc(fire_at)
            ):
                raise ControlError("invalid_schedule_time", "control.partial_day_fire", 400)
            if fire_at is not None and utc(fire_at) != utc(schedule["next_fire_at"]):
                return None
            marker = self._day_marker(schedule_id, day)
            job = None
            if marker is None:
                from medqc_ingest.control.cache_day_scope import partial_units

                template = schedule["config"]["request"]
                names = template["interfaces"]
                proofs = self.partial_day_inventory(day, names)
                missing = sorted(set(names) - proofs.keys())
                if proofs != expect_proofs or bool(missing) != (request is not None):
                    raise ControlError("partial_day_changed", "control.partial_day_inventory", 409)
                expected = dict(template, start_date=day, end_date=day, reused_cache=proofs)
                expected["units"] = partial_units(expected)
                if request is not None:
                    if expected != request:
                        raise ControlError("invalid_request", "control.partial_day_scope", 409)
                    job = self.submit(
                        request, "schedule", f"schedule:{schedule_id}:day:{day}", "schedule"
                    )
                job_id = job["job_id"] if job else None
                self._event(
                    "partial_day_recorded",
                    schedule_id=schedule_id,
                    job_id=job_id,
                    details={
                        "day": day,
                        "version": version,
                        "reused_cache": proofs,
                        "missing_interfaces": missing,
                    },
                )
            else:
                job_id = marker["job_id"]
            if fire_at is not None and next_fire is not None:
                fire_at, next_fire = iso(utc(fire_at)), iso(utc(next_fire))
                if job_id is not None:
                    self.fires[schedule_id + ":" + fire_at] = {
                        "schedule_id": schedule_id,
                        "fire_at": fire_at,
                        "job_id": job_id,
                        "version": version,
                    }
                schedule.update(next_fire_at=next_fire, updated_at=iso(self._now()))
                self._event(
                    "partial_day_fire",
                    schedule_id=schedule_id,
                    job_id=job_id,
                    details={"day": day, "fire_at": fire_at, "next_fire_at": next_fire},
                )
            return job

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ControlError("invalid_limit", "control.list", 400)
        with self._lock:
            rows = sorted(
                self.jobs.values(), key=lambda j: (j["created_at"], j["job_id"]), reverse=True
            )
            return [self._public(row) for row in rows[:limit]]

    def units(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._job(job_id)
            return copy.deepcopy(
                sorted(
                    (u for u in self.job_units.values() if u["job_id"] == job_id),
                    key=lambda u: u["sequence"],
                )
            )

    def _owned(self, job: dict[str, Any], token: str, *, allow_expired: bool = False) -> bool:
        return bool(
            job["status"] == "running"
            and job["lease_token"] == token
            and (allow_expired or utc(job["lease_expires_at"]) > self._now())
        )

    def _attempt_end(self, job: dict[str, Any], status: str, error: dict[str, Any]) -> None:
        for attempt in self.attempts.values():
            if attempt["job_id"] == job["job_id"] and attempt["status"] == "running":
                attempt.update(
                    status=status, finished_at=iso(self._now()), error=copy.deepcopy(error)
                )

    def claim(
        self,
        worker_id: str,
        lease_seconds: int = 180,
        retry_limit: int = 2,
        retry_delays: tuple[float, ...] = (30.0, 120.0),
    ) -> dict[str, Any] | None:
        label(worker_id, "control.worker_id")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 3600:
            raise ControlError("invalid_lease", "control.claim", 400)
        if (
            type(retry_limit) is not int
            or not 0 <= retry_limit <= 2
            or len(retry_delays) < retry_limit
            or any(type(v) not in {int, float} or not 0 <= v <= 86400 for v in retry_delays)
        ):
            raise ControlError("invalid_retry_policy", "control.claim", 400)
        with self._lock:
            for job in self.jobs.values():
                if job["status"] == "running" and utc(job["lease_expires_at"]) <= self._now():
                    job.update(status="recovery_required", updated_at=iso(self._now()))
                    self._attempt_end(job, "recovery_required", {"code": "lease_expired"})
                    self._event("lease_expired", job_id=job["job_id"])
            if any(j["status"] in ACTIVE for j in self.jobs.values()):
                return None
            # 到期失败意图与领取在同一事务内兑现；旧租约不明的任务绝不走此路径。
            for candidate in self.jobs.values():
                if (
                    candidate["status"] == "failed"
                    and not candidate["cancel_requested"]
                    and candidate.get("next_retry_at") is not None
                    and utc(candidate["next_retry_at"]) <= self._now()
                    and candidate["attempt_count"] <= retry_limit
                    and candidate["attempt_count"]
                    <= (candidate.get("retry_policy") or {"limit": 0})["limit"]
                ):
                    self._reset_failed(candidate)
                    self._event("automatic_retry_due", job_id=candidate["job_id"])
            queued = sorted(
                (j for j in self.jobs.values() if j["status"] == "queued"),
                key=lambda j: (j["idempotency_key"].startswith("schedule:diagnosis-followup:"),
                               j["created_at"], j["job_id"]),
            )
            if not queued:
                return None
            job = queued[0]
            if job.get("retry_policy") is None:
                job["retry_policy"] = {"limit": retry_limit, "delays": list(retry_delays)}
            token, now = str(uuid4()), self._now()
            job.update(
                status="running",
                worker_id=worker_id,
                lease_token=token,
                lease_expires_at=iso(now + timedelta(seconds=lease_seconds)),
                updated_at=iso(now),
                attempt_count=job["attempt_count"] + 1,
                cancel_requested=False,
            )
            attempt_id = str(uuid4())
            self.attempts[attempt_id] = {
                "attempt_id": attempt_id,
                "job_id": job["job_id"],
                "number": job["attempt_count"],
                "worker_id": worker_id,
                "status": "running",
                "started_at": iso(now),
                "finished_at": None,
                "error": {},
            }
            self._event("claimed", job_id=job["job_id"])
            return dict(self._public(job), lease_token=token)

    def bind_execution(self, job_id: str, token: str, identity: str) -> bool:
        if not isinstance(identity, str) or re.fullmatch(r"v1:[a-f0-9]{64}", identity) is None:
            raise ControlError("invalid_identity", "control.binding", 400)
        with self._lock:
            job = self._job(job_id)
            if not self._owned(job, token):
                return False
            previous = job.get("binding_identity")
            completed = any(
                unit["job_id"] == job_id and unit["status"] in UNIT_DONE
                for unit in self.job_units.values()
            )
            if previous != identity and (previous is not None or completed):
                self.mark_recovery(
                    job_id,
                    token,
                    "binding_identity_mismatch" if previous else "legacy_binding_unknown",
                )
                return False
            if previous is None:
                job.update(binding_identity=identity, updated_at=iso(self._now()))
                self._event("binding_frozen", job_id=job_id)
            return True

    def heartbeat(self, job_id: str, token: str, lease_seconds: int = 180) -> bool:
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 3600:
            raise ControlError("invalid_lease", "control.heartbeat", 400)
        with self._lock:
            job = self._job(job_id)
            if not self._owned(job, token):
                return False
            job.update(
                lease_expires_at=iso(self._now() + timedelta(seconds=lease_seconds)),
                updated_at=iso(self._now()),
            )
            return True

    def start_unit(self, job_id: str, token: str, unit_id: str) -> bool:
        with self._lock:
            job, unit = self._job(job_id), self.job_units.get(unit_id)
            if (
                not self._owned(job, token)
                or job["cancel_requested"]
                or unit is None
                or unit["job_id"] != job_id
                or unit["status"] != "queued"
            ):
                return False
            if any(
                u["job_id"] == job_id and u["status"] == "running" for u in self.job_units.values()
            ):
                return False
            unit.update(status="running", updated_at=iso(self._now()))
            if job["request"].get("plan_version") == 2:
                unit["execution_attempts"] = unit.get("execution_attempts", 0) + 1
                unit.pop("retry_at", None)
            self._event("unit_started", job_id=job_id, details={"unit_id": unit_id})
            return True

    def finish_unit(
        self, job_id: str, token: str, unit_id: str, status: str, result: dict[str, Any]
    ) -> bool:
        cleaned = safe_result(result)
        if status not in UNIT_FINAL:
            raise ControlError("invalid_status", "control.unit_finish", 400)
        with self._lock:
            job, unit = self._job(job_id), self.job_units.get(unit_id)
            if (
                not self._owned(job, token)
                or unit is None
                or unit["job_id"] != job_id
                or unit["status"] != "running"
            ):
                return False
            unit.update(status=status, result=cleaned, updated_at=iso(self._now()))
            if (
                job["request"].get("plan_version") == 2
                and status == "failed"
                and cleaned.get("retry_policy") == "bounded"
            ):
                attempt = unit.get("execution_attempts", 1)
                unit["retry_at"] = iso(
                    self._now()
                    + timedelta(seconds=min(120, 30 * 2 ** (attempt - 1)) + random.uniform(0, 5))
                )
            self._event(
                "unit_finished",
                job_id=job_id,
                details={"unit_id": unit_id, "status": status, "result": cleaned},
            )
            self._counts(job)
            return True

    def _counts(self, job: dict[str, Any]) -> None:
        counts: dict[str, int] = {}
        for unit in self.job_units.values():
            if unit["job_id"] == job["job_id"]:
                for key, value in unit["result"].get("counts", {}).items():
                    counts[key] = counts.get(key, 0) + value
                for key in ("selected", "written", "confirmed_after_recovery"):
                    if unit["result"].get(key) is not None:
                        counts[key] = counts.get(key, 0) + unit["result"][key]
        job.update(counts=counts, updated_at=iso(self._now()))

    def finish_job(
        self, job_id: str, token: str, status: str, error: dict[str, Any] | None = None
    ) -> bool:
        cleaned = safe_result(error)
        if status not in FINISHED:
            raise ControlError("invalid_status", "control.job_finish", 400)
        with self._lock:
            job = self._job(job_id)
            if not self._owned(job, token):
                return False
            units = [u for u in self.job_units.values() if u["job_id"] == job_id]
            if status in {"succeeded", "completed_with_source_limitations"}:
                if any(u["status"] not in UNIT_DONE for u in units):
                    return False
                limited = any(u["status"] == "source_limited" for u in units)
                if limited != (status == "completed_with_source_limitations"):
                    return False
            if status == "cancelled" and any(u["status"] == "running" for u in units):
                return False
            if status in {"cancelled", "failed"}:
                for unit in units:
                    if status == "cancelled" and unit["status"] == "queued":
                        unit.update(status="cancelled", updated_at=iso(self._now()))
                    elif status == "failed" and unit["status"] == "running":
                        unit.update(status="failed", result=cleaned, updated_at=iso(self._now()))
            self._attempt_end(job, status, cleaned)
            job.update(
                status=status,
                error=cleaned,
                updated_at=iso(self._now()),
                lease_token=None,
                lease_expires_at=None,
            )
            job["next_retry_at"] = None
            policy = job.get("retry_policy") or {"limit": 0, "delays": []}
            attempt = job["attempt_count"]
            if (
                status == "failed"
                and not job["cancel_requested"]
                and 1 <= attempt <= policy["limit"]
                and cleaned.get("error_kind")
                in {"source_connect_error", "ingest_connect_error", "cdm_connect_error"}
                and cleaned.get("sqlstate")
                in {"08001", "08003", "08006", "08S01", "HYT00", "HYT01"}
            ):
                job["next_retry_at"] = iso(
                    self._now() + timedelta(seconds=policy["delays"][attempt - 1])
                )
            self._event("finished", job_id=job_id, details={"status": status, "error": cleaned})
            return True

    def mark_recovery(self, job_id: str, token: str, reason: str) -> bool:
        cleaned = safe_result({"code": reason})
        with self._lock:
            job = self._job(job_id)
            if not self._owned(job, token, allow_expired=True):
                return False
            job.update(status="recovery_required", error=cleaned, updated_at=iso(self._now()))
            self._attempt_end(job, "recovery_required", cleaned)
            self._event("recovery_required", job_id=job_id, details=cleaned)
            return True

    def cancel(self, job_id: str, actor_id: str) -> dict[str, Any]:
        label(actor_id, "control.actor")
        with self._lock:
            job = self._job(job_id)
            if job["status"] == "failed":
                job.update(cancel_requested=True, next_retry_at=None, updated_at=iso(self._now()))
                self._event("cancel_requested", job_id=job_id, actor_id=actor_id)
                return self._public(job)
            if job["status"] in FINISHED:
                return self._public(job)
            if job["status"] == "recovery_required":
                raise ControlError("recovery_required", "control.cancel", 409)
            job.update(cancel_requested=True, next_retry_at=None, updated_at=iso(self._now()))
            if job["status"] == "queued":
                job["status"] = "cancelled"
                for unit in self.job_units.values():
                    if unit["job_id"] == job_id and unit["status"] == "queued":
                        unit.update(status="cancelled", updated_at=iso(self._now()))
            self._event("cancel_requested", job_id=job_id, actor_id=actor_id)
            return self._public(job)

    def _reset_failed(self, job: dict[str, Any], unit_ids: set[str] | None = None) -> None:
        for unit in self.job_units.values():
            if (
                unit["job_id"] == job["job_id"]
                and unit["status"] not in UNIT_DONE
                and (unit_ids is None or unit["unit_id"] in unit_ids)
            ):
                unit.update(status="queued", result={}, updated_at=iso(self._now()))
        job.update(
            status="queued",
            error={},
            cancel_requested=False,
            lease_token=None,
            lease_expires_at=None,
            worker_id=None,
            next_retry_at=None,
            updated_at=iso(self._now()),
        )
        self._counts(job)

    def retry_transient(self, job_id: str, actor_id: str, maximum: int = 2) -> bool:
        """恢复后仍使用持久化单元预算；不会顺带重试合同错误。"""
        label(actor_id, "control.actor")
        if type(maximum) is not int or not 0 <= maximum <= 2:
            raise ControlError("invalid_retry_budget", "control.retry_transient")
        with self._lock:
            job = self._job(job_id)
            if (
                job["status"] != "failed"
                or job["request"].get("plan_version") != 2
                or job["cancel_requested"]
                or (
                    job.get("error", {}).get("failure_scope") == "global"
                    and job.get("error", {}).get("retry_policy") != "bounded"
                )
            ):
                return False
            units = [u for u in self.job_units.values() if u["job_id"] == job_id]
            eligible = [
                u
                for u in units
                if u["status"] == "failed"
                and u["result"].get("retry_policy") == "bounded"
                and u.get("execution_attempts", 0) <= maximum
                and utc(u["retry_at"]) <= self._now()
            ]
            identifiers = {u["unit_id"] for u in eligible}
            for u in units:
                if (
                    u["phase"] == "publish"
                    and u["status"] == "failed"
                    and u["result"].get("code") == "dependency_failed"
                    and any(
                        e["interface_name"] == u["interface_name"]
                        and e["source_date"] == u["source_date"]
                        for e in eligible
                    )
                ):
                    identifiers.add(u["unit_id"])
            if not identifiers:
                return False
            self._reset_failed(job, identifiers)
            self._event("transient_retried", job_id=job_id, actor_id=actor_id)
            return True

    def due_retry_jobs(self, maximum: int = 2) -> list[str]:
        return [
            j["job_id"]
            for j in self.list_jobs(200)
            if j["status"] == "failed"
            and "binding_identity" in j and "next_retry_at" in j
            and j["request"].get("plan_version") == 2
            and any(
                u["status"] == "failed"
                and u["result"].get("retry_policy") == "bounded"
                and u.get("execution_attempts", 0) <= maximum
                and utc(u["retry_at"]) <= self._now()
                for u in self.units(j["job_id"])
            )
        ]

    def retry(self, job_id: str, actor_id: str) -> dict[str, Any]:
        label(actor_id, "control.actor")
        with self._lock:
            job = self._job(job_id)
            if job["status"] not in {"failed", "cancelled"}:
                raise ControlError("invalid_transition", "control.retry", 409)
            self._reset_failed(job)
            self._event("retried", job_id=job_id, actor_id=actor_id)
            return self._public(job)

    def list_recovery(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._public(j) for j in self.jobs.values() if j["status"] == "recovery_required"
            ]

    def reconcile(
        self, job_id: str, actor_id: str, decision: str, proof: dict[str, Any]
    ) -> dict[str, Any]:
        label(actor_id, "control.actor")
        required = {"executor_stopped", "target_locks_clear", "batches_checked"}
        if (
            not isinstance(proof, dict)
            or not all(proof.get(k) is True for k in required)
            or set(proof) - required - {"commit_state", "verification"}
        ):
            raise ControlError("recovery_proof_required", "control.reconcile", 409)
        if proof.get("commit_state", "idempotent_retry") not in {
            "not_committed",
            "committed_verified",
            "idempotent_retry",
        } or proof.get("verification", "operator-attested") not in {
            "operator-attested",
            "callback-verified",
        }:
            raise ControlError("invalid_recovery_proof", "control.reconcile", 400)
        if decision not in {"retry", "fail", "cancel"}:
            raise ControlError("invalid_decision", "control.reconcile", 400)
        with self._lock:
            job = self._job(job_id)
            if job["status"] != "recovery_required":
                raise ControlError("invalid_transition", "control.reconcile", 409)
            if decision == "retry":
                self._reset_failed(job)
            else:
                self._reset_failed(job)
                job["status"] = "failed" if decision == "fail" else "cancelled"
                for unit in self.job_units.values():
                    if unit["job_id"] == job_id and unit["status"] == "queued":
                        unit["status"] = "cancelled" if decision == "cancel" else "failed"
            self._event(
                "reconciled",
                job_id=job_id,
                actor_id=actor_id,
                details={
                    "decision": decision,
                    "proof": proof,
                    "verification": proof.get("verification", "operator-attested"),
                },
            )
            return self._public(job)

    def _schedule(self, schedule_id: str) -> dict[str, Any]:
        if schedule_id not in self.schedules:
            raise ControlError("not_found", "control.schedule", 404)
        return self.schedules[schedule_id]

    def create_schedule(self, config: dict[str, Any], actor_id: str) -> dict[str, Any]:
        label(actor_id, "control.actor")
        if not isinstance(config, dict) or set(config) - {
            "request",
            "frequency",
            "local_time",
            "weekday",
            "window_days",
            "timezone",
            "initial_partial_day",
        }:
            raise ControlError("invalid_schedule", "control.schedule_config", 400)
        self._next_fire(config)  # 即使默认禁用，也不持久化无效或夹带秘密的计划结构。
        with self._lock:
            schedule_id, now = str(uuid4()), iso(self._now())
            schedule = {
                "schedule_id": schedule_id,
                "version": 1,
                "enabled": False,
                "config": copy.deepcopy(config),
                "next_fire_at": None,
                "created_at": now,
                "updated_at": now,
            }
            self.schedules[schedule_id] = schedule
            self._event("schedule_created", schedule_id=schedule_id, actor_id=actor_id)
            return copy.deepcopy(schedule)

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(list(self.schedules.values()))

    def save_disabled_schedule(
        self, schedule_id: str, version: int | None, config: dict[str, Any], actor_id: str
    ) -> dict[str, Any]:
        """客户端 UUID 保证首次保存幂等；同一事务内禁止写活动计划。"""
        try:
            if str(UUID(schedule_id)) != schedule_id:
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ControlError("invalid_identifier", "control.schedule_draft", 422) from None
        label(actor_id, "control.actor")
        if version is not None:
            version_number(version)
        from medqc_ingest.control.scheduler import _shape

        normalized = _shape(config)
        if normalized != config:
            raise ControlError("invalid_schedule", "control.schedule_draft", 422)
        with self._lock:
            existing = self.schedules.get(schedule_id)
            if existing is not None:
                if existing["enabled"]:
                    raise ControlError("schedule_enabled", "control.schedule_draft", 409)
                if (
                    existing["config"] == config
                    and existing.get("actor_id") == actor_id
                    and (
                        version is None
                        and existing["version"] == 1
                        or version is not None
                        and existing["version"] in {version, version + 1}
                    )
                ):
                    return copy.deepcopy(existing)
                if version is None or existing["version"] != version:
                    raise ControlError("version_conflict", "control.schedule_draft", 409)
                existing.update(
                    config=copy.deepcopy(config),
                    version=version + 1,
                    next_fire_at=None,
                    actor_id=actor_id,
                    updated_at=iso(self._now()),
                )
                self._event("schedule_updated", schedule_id=schedule_id, actor_id=actor_id)
                return copy.deepcopy(existing)
            if version is not None:
                raise ControlError("not_found", "control.schedule_draft", 404)
            now = iso(self._now())
            row = {
                "schedule_id": schedule_id,
                "version": 1,
                "enabled": False,
                "config": copy.deepcopy(config),
                "next_fire_at": None,
                "actor_id": actor_id,
                "created_at": now,
                "updated_at": now,
            }
            self.schedules[schedule_id] = row
            self._event("schedule_created", schedule_id=schedule_id, actor_id=actor_id)
            return copy.deepcopy(row)

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self.schedules.get(schedule_id))

    def update_schedule(
        self, schedule_id: str, version: int, changes: dict[str, Any], actor_id: str
    ) -> dict[str, Any]:
        label(actor_id, "control.actor")
        version_number(version)
        with self._lock:
            schedule = self._schedule(schedule_id)
            if schedule["version"] != version:
                raise ControlError("version_conflict", "control.schedule_update", 409)
            if set(changes) - {
                "request",
                "frequency",
                "local_time",
                "weekday",
                "window_days",
                "timezone",
                "initial_partial_day",
            }:
                raise ControlError("invalid_schedule", "control.schedule_update", 400)
            config = copy.deepcopy(changes)
            self._next_fire(config)  # 完整规范配置替换，不将旧weekly字段重新合并回来。
            fire = self._next_fire(config) if schedule["enabled"] else None
            schedule.update(
                config=config, version=version + 1, next_fire_at=fire, updated_at=iso(self._now())
            )
            self._event("schedule_updated", schedule_id=schedule_id, actor_id=actor_id)
            return copy.deepcopy(schedule)

    def _next_fire(self, config: dict[str, Any]) -> str:
        from medqc_ingest.control.scheduler import next_fire_at

        return next_fire_at(config, self._now())

    def set_schedule_enabled(
        self, schedule_id: str, version: int, enabled: bool, actor_id: str
    ) -> dict[str, Any]:
        label(actor_id, "control.actor")
        version_number(version)
        if type(enabled) is not bool:
            raise ControlError("invalid_schedule", "control.schedule_enabled", 400)
        with self._lock:
            schedule = self._schedule(schedule_id)
            if schedule["version"] != version:
                raise ControlError("version_conflict", "control.schedule_enabled", 409)
            fire = self._next_fire(schedule["config"]) if enabled else None
            schedule.update(
                enabled=enabled, next_fire_at=fire, version=version + 1, updated_at=iso(self._now())
            )
            self._event(
                "schedule_enabled" if enabled else "schedule_disabled",
                schedule_id=schedule_id,
                actor_id=actor_id,
            )
            return copy.deepcopy(schedule)

    def due_schedules(self, now: str) -> list[dict[str, Any]]:
        when = utc(now)
        with self._lock:
            return copy.deepcopy(
                [
                    s
                    for s in self.schedules.values()
                    if s["enabled"]
                    and s["next_fire_at"] is not None
                    and utc(s["next_fire_at"]) <= when
                ]
            )

    def enqueue_schedule(
        self,
        schedule_id: str,
        version: int,
        fire_at: str,
        request: dict[str, Any],
        next_fire_at: str,
    ) -> dict[str, Any] | None:
        version_number(version)
        fire_at, next_fire_at = iso(utc(fire_at)), iso(utc(next_fire_at))
        if utc(next_fire_at) <= utc(fire_at):
            raise ControlError("invalid_schedule_time", "control.schedule_fire", 400)
        with self._lock:
            schedule = self._schedule(schedule_id)
            fire_key = schedule_id + ":" + fire_at
            if (
                fire_key in self.fires
                or not schedule["enabled"]
                or schedule["version"] != version
                or schedule["next_fire_at"] is None
                or utc(schedule["next_fire_at"]) != utc(fire_at)
            ):
                return None
            day = request.get("start_date")
            if (
                isinstance(day, str)
                and request.get("end_date") == day
                and request.get("profile") == "accepted_manual"
                and self._day_marker(schedule_id, day)
            ):
                return self.enqueue_partial_day(
                    schedule_id, version, day, None, {}, fire_at=fire_at, next_fire=next_fire_at
                )
            job = self.submit(request, "schedule", "schedule:" + fire_key, "schedule")
            self.fires[fire_key] = {
                "schedule_id": schedule_id,
                "fire_at": fire_at,
                "version": version,
                "job_id": job["job_id"],
            }
            schedule.update(next_fire_at=next_fire_at, updated_at=iso(self._now()))
            self._event("schedule_fired", schedule_id=schedule_id, job_id=job["job_id"])
            return job
