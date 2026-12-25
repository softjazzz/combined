"""已有Caché发布回执驱动的日常病程补缺任务。"""

import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from medqc_ingest.clinical_visit_index import VisitIndexPolicy
from medqc_ingest.config import source_zone
from medqc_ingest.control.cache_day_proof import valid_cache_dependency as _valid_dependency
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.profiles import (
    DAILY_CACHE_INTERFACES,
    FOUR_DOCUMENT_CACHE_INTERFACES,
    FOUR_DOCUMENT_SCHEDULE_INTERFACES,
    SENIOR_CACHE_INTERFACES,
)
from medqc_ingest.daily_dual import last_closed_days, published_pair
from medqc_ingest.daily_dual_runner import INTERFACE, PROFILE, followup, freeze_binding_snapshot
from medqc_ingest.domain import IngestError, canonical_json, sha256_hex

RX_INTERFACE = "clinical.public.inpat_prescription"
RX_CACHE = frozenset({"web.mr", "web.discharge_record"})
SENIOR_INTERFACE = "clinical.public.senior_course_record"
CONSULT_INTERFACE = "clinical.public.consultation_record"
CONSULT_CACHE = frozenset({"web.discharge_record"})


@dataclass(frozen=True)
class DailyFiles:
    case_bindings: Path | None
    state_directory: Path
    four_documents: bool = False
    visit_index: VisitIndexPolicy | None = None
    senior_approval_ref: str | None = None
    discharge_roster: bool = False
    scan_from_day: date | None = None
    late_four_from_day: date | None = None

    rx_from_day: date | None = None
    rx_approval_ref: str | None = None
    rx_source_user: str | None = None
    rx_password_file: Path | None = None
    serial_from_day: date | None = None

    serial_approval_ref: str | None = None

    isolated_document_policy: bool = False
    clinical_consult: bool = False

    def roster_digest(self, day):
        if self.isolated_document_policy:
            return sha256_hex(canonical_json([self.visit_index.digest(), "documents-v1",
                self.serial_from_day.isoformat() if self.serial_from_day else None, self.serial_approval_ref]))
        policy = self.visit_index
        if not policy:
            return None
        if not self.serial_from_day or day < self.serial_from_day:
            return policy.digest()
        return sha256_hex(
            canonical_json(
                [
                    policy.digest(),
                    "surgery-serial-date-v2",
                    self.serial_from_day.isoformat(),
                    self.serial_approval_ref,
                ]
            )
        )

    def rx_digest(self):
        return sha256_hex(
            canonical_json(
                [
                    "clinical-rx-v1",
                    self.visit_index.digest(),
                    self.rx_from_day.isoformat(),
                    self.rx_approval_ref,
                    self.rx_source_user,
                ]
            )
        )

    def senior_policy_digest(self):
        return sha256_hex(
            canonical_json(
                ["senior-directory-time-v1", self.visit_index.digest(), self.senior_approval_ref]
            )
        )

    def consult_policy_digest(self):
        return sha256_hex(
            canonical_json(["clinical-consult-v1", self.visit_index.digest()])
        )

    @classmethod
    def from_file(cls, path):
        from medqc_ingest.control.runtime import _json_file

        value = _json_file(path).get("daily_dual")
        return cls.load(value) if value is not None else None

    @classmethod
    def load(cls, value):
        from medqc_ingest.control.runtime import _file, _object, _require

        value = _object(
            value,
            {
                "case_bindings",
                "state_directory",
                "four_documents",
                "visit_index",
                "senior_directory_time",
                "discharge_roster",
                "scan_from_day",
                "isolated_document_policy",
                "isolated_surgery_serial_from_day",
                "surgery_serial",
                "late_four_from_day",
                "discharge_prescriptions",
                "clinical_consult",
            },
            "daily_dual_configuration",
        )
        four_documents = value.get("four_documents", False)
        _require(type(four_documents) is bool, "daily_dual_four_documents")
        _require(isinstance(value.get("state_directory"), str), "daily_dual_state_directory")
        directory = Path(value["state_directory"])
        _require(
            directory.is_absolute() and directory.is_dir() and not directory.is_symlink(),
            "daily_dual_state_directory",
        )
        policy = None
        case_file = None
        if "visit_index" in value:
            _require(
                four_documents and "case_bindings" not in value, "four_visit_index_configuration"
            )
            policy = VisitIndexPolicy.load(value["visit_index"])
        else:
            case_file = _file(
                value.get("case_bindings"), "daily_dual_case_bindings", must_exist=False
            )
        senior_ref = None
        if "senior_directory_time" in value:
            option = _object(
                value["senior_directory_time"], {"approval_ref"}, "senior_directory_option"
            )
            senior_ref = option.get("approval_ref")
            _require(
                policy is not None
                and isinstance(senior_ref, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", senior_ref),
                "senior_directory_approval",
            )
        discharge_roster = value.get("discharge_roster", False)
        _require(
            type(discharge_roster) is bool and (not discharge_roster or policy is not None),
            "daily_dual_discharge_roster",
        )
        boundary = None
        if "scan_from_day" in value:
            try:
                boundary = date.fromisoformat(value["scan_from_day"])
            except (TypeError, ValueError):
                raise ControlError("configuration_error", "daily_dual_scan_from_day", 503) from None
            _require(
                discharge_roster
                and policy is not None
                and boundary.isoformat() == value["scan_from_day"]
                and boundary.isoformat() >= policy.first_discharge_day,
                "daily_dual_scan_from_day",
            )
        late = None
        if "late_four_from_day" in value:
            try:
                late = date.fromisoformat(value["late_four_from_day"])
            except (TypeError, ValueError):
                raise ControlError("configuration_error", "late_four_from_day", 503) from None
            _require(
                boundary is not None
                and late >= boundary
                and late.isoformat() == value["late_four_from_day"],
                "late_four_from_day",
            )
        serial_day = None
        if "isolated_surgery_serial_from_day" in value:
            try:
                serial_day = date.fromisoformat(value["isolated_surgery_serial_from_day"])
            except (TypeError, ValueError):
                raise ControlError("configuration_error", "serial_day", 503) from None
            _require(
                boundary
                and serial_day >= boundary
                and policy.target == "isolated"
                and serial_day.isoformat() == value["isolated_surgery_serial_from_day"],
                "serial_isolated_only",
            )
        rx_day = rx_ref = rx_user = rx_file = None
        if "discharge_prescriptions" in value:
            option = _object(
                value["discharge_prescriptions"],
                {"approval_ref", "from_day", "source_user", "password_file"},
                "rx_option",
            )
            try:
                rx_day = date.fromisoformat(option.get("from_day"))
            except (TypeError, ValueError):
                raise ControlError("configuration_error", "rx_from_day", 503) from None
            rx_ref = option.get("approval_ref")
            _require(
                boundary
                and rx_day >= boundary
                and rx_day.isoformat() == option["from_day"]
                and isinstance(rx_ref, str)
                and rx_ref != senior_ref
                and rx_ref != policy.approval_ref
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", rx_ref),
                "rx_authorization",
            )
            if policy.target == "formal":
                rx_user = option.get("source_user")
                _require(
                    isinstance(rx_user, str)
                    and re.fullmatch("[a-z][a-z0-9_]{1,62}", rx_user)
                    and rx_user != "postgres",
                    "rx_source_user",
                )
                rx_file = _file(option.get("password_file"), "rx_password_file")
            else:
                _require(set(option) == {"approval_ref", "from_day"}, "rx_isolated")
        serial_ref = None
        if "surgery_serial" in value:
            cfg = _object(value["surgery_serial"], {"approval_ref", "from_day"}, "serial_option")
            serial_ref = cfg.get("approval_ref")
            try:
                start = date.fromisoformat(cfg.get("from_day"))
            except (ValueError, TypeError):
                raise ControlError("configuration_error", "serial_day", 503) from None
            _require(
                boundary
                and serial_day is None
                and start >= boundary
                and cfg["from_day"] == start.isoformat()
                and isinstance(serial_ref, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", serial_ref)
                and serial_ref not in (rx_ref, senior_ref, policy.approval_ref),
                "serial_approval",
            )
            if policy.target == "formal":
                from medqc_ingest.surgery_standard import SERIAL_RELEASES

                _require(
                    (serial_ref, start.isoformat(), policy.digest()) in SERIAL_RELEASES,
                    "serial_release_locked",
                )
            serial_day = start
        candidate = value.get("isolated_document_policy", False)
        _require(type(candidate) is bool and (not candidate or (
            policy and policy.target=="isolated" and four_documents and discharge_roster
        )), "document_policy_scope")
        clinical_consult = value.get("clinical_consult", False)
        _require(
            type(clinical_consult) is bool and (not clinical_consult or policy is not None),
            "daily_dual_clinical_consult",
        )
        return cls(
            case_file,
            directory,
            four_documents,
            policy,
            senior_ref,
            discharge_roster,
            boundary,
            late,
            rx_day,
            rx_ref,
            rx_user,
            rx_file,
            serial_day,
            serial_ref,
            candidate,
            clinical_consult,
        )


def validate_request(request, *, single_day_trial=False):
    invalid = ControlError("invalid_request", "daily_dual_job_evidence", 400)
    try:
        day = date.fromisoformat(request["start_date"])
        plan = request["daily_dual_evidence"]
        observation = date.fromisoformat(plan["observation"])
        dependencies = plan["dependencies"]
        four_documents = plan.get("four_documents") is True
        indexed = "binding_policy_sha256" in plan
        rx = request["interfaces"] == [RX_INTERFACE]
        senior = request["interfaces"] == [SENIOR_INTERFACE]
        consult = request["interfaces"] == [CONSULT_INTERFACE]
        interface = (
            RX_INTERFACE
            if rx
            else SENIOR_INTERFACE
            if senior
            else CONSULT_INTERFACE
            if consult
            else INTERFACE
        )
        hash_field = "binding_policy_sha256" if indexed else "binding_sha256"
        keys = {"observation", "dependencies", hash_field}
        expected = FOUR_DOCUMENT_CACHE_INTERFACES if four_documents else DAILY_CACHE_INTERFACES
        # 保留已入队的旧四接口任务及单日试跑的证据格式。
        allowed_scopes = [expected]
        if rx:
            allowed_scopes = [RX_CACHE]
        elif senior:
            allowed_scopes = [SENIOR_CACHE_INTERFACES]
        elif consult:
            allowed_scopes = [CONSULT_CACHE]
        elif four_documents and not single_day_trial:
            allowed_scopes.append(FOUR_DOCUMENT_SCHEDULE_INTERFACES)
        if "late_four" in plan:
            if (
                plan["late_four"] is not True
                or (observation - day).days not in (10, 14)
                or not four_documents
                or not indexed
                or senior
                or consult
                or single_day_trial
            ):
                raise invalid
            keys.add("late_four")
            allowed_scopes = [FOUR_DOCUMENT_SCHEDULE_INTERFACES]
        if "roster_mode" in plan:
            if (
                senior
                or consult
                or single_day_trial
                or not four_documents
                or not indexed
                or plan["roster_mode"] not in ("mr_and_discharge", "discharge_only")
            ):
                raise invalid
            keys.add("roster_mode")
            allowed_scopes = [FOUR_DOCUMENT_SCHEDULE_INTERFACES]
        if (
            request["profile"] != PROFILE
            or request["interfaces"] != [interface]
            or request["plan_version"] != 2
            or request["mode"] != "replay"
            or request["publish"] is not True
            or day.isoformat() != request["start_date"]
            or day.isoformat() != request["end_date"]
            or request["units"]
            != [{"interface_name": interface, "source_date": day.isoformat(), "phase": "extract"}]
            or set(plan) != (keys | {"four_documents"} if four_documents else keys)
            or (observation - day).days < 1
            or (not single_day_trial and not plan.get("late_four") and (observation - day).days > 7)
            or ((senior or rx or consult) and (not indexed or four_documents or single_day_trial))
            or (
                indexed
                and not senior
                and not rx
                and not consult
                and (not four_documents or single_day_trial)
            )
            or not re.fullmatch("[0-9a-f]{64}", plan[hash_field])
            or set(dependencies) not in allowed_scopes
        ):
            raise invalid
        if not all(_valid_dependency(proof) for proof in dependencies.values()):
            raise invalid
    except (KeyError, ValueError, TypeError, AttributeError):
        raise invalid from None


def ready_request(
    units,
    day,
    observation,
    *,
    four_documents=False,
    scheduled=False,
    senior=False,
    rx=False,
    consult=False,
):
    interface = (
        RX_INTERFACE
        if rx
        else SENIOR_INTERFACE
        if senior
        else CONSULT_INTERFACE
        if consult
        else INTERFACE
    )
    interfaces = DAILY_CACHE_INTERFACES
    if rx:
        interfaces = RX_CACHE
    elif senior:
        interfaces = SENIOR_CACHE_INTERFACES
    elif consult:
        interfaces = CONSULT_CACHE
    elif four_documents:
        interfaces = (
            FOUR_DOCUMENT_SCHEDULE_INTERFACES if scheduled else FOUR_DOCUMENT_CACHE_INTERFACES
        )
    interfaces = tuple(sorted(interfaces))
    pair = published_pair(units, day.isoformat(), interfaces)
    if pair is None:
        return None
    dependencies = {}
    for unit in pair:
        proof = {
            "batch": unit.get("extract_batch"),
            "operation": unit.get("unit_id"),
            "selected": unit["result"]["selected"],
            "written": unit["result"].get("written"),
        }
        if not _valid_dependency(proof):
            return None
        dependencies[unit["interface_name"]] = proof
    request = {
        "profile": PROFILE,
        "interfaces": [interface],
        "mode": "replay",
        "plan_version": 2,
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "publish": True,
        "units": [
            {"interface_name": interface, "source_date": day.isoformat(), "phase": "extract"}
        ],
        "daily_dual_evidence": {
            "observation": observation.isoformat(),
            "dependencies": dependencies,
        },
    }
    if four_documents:
        request["daily_dual_evidence"]["four_documents"] = True
    return request


def binding_scope(request):
    plan = request["daily_dual_evidence"]
    parts = [request["start_date"], plan["observation"], plan["dependencies"]]
    if "binding_policy_sha256" in plan:
        parts.append(plan["binding_policy_sha256"])
    if "roster_mode" in plan:
        parts.extend(["discharge-roster-v1", plan["roster_mode"]])
    return sha256_hex(canonical_json(parts))


class DailyFollowups:
    def __init__(self, schedules, repository, files):
        self.schedules, self.repository, self.files = schedules, repository, files
        self.next_scan = None

    def tick(self, now=None):
        result = self.schedules.tick(now)
        current = now or datetime.now(timezone.utc)
        if self.next_scan and current < self.next_scan:
            return result
        self.next_scan = current + timedelta(seconds=60)
        days = last_closed_days(current)
        if self.files.scan_from_day is not None:
            days = [day for day in days if day >= self.files.scan_from_day]
            if not days:
                return result
        today = current.astimezone(source_zone("Asia/Shanghai")).date()
        # 原有七日扫描优先。延长回访须另配生效日，不扩大查房或东华采集范围。
        late_days = set()
        if self.files.late_four_from_day:
            late_days = {
                today - timedelta(days=n)
                for n in (10, 14)
                if today - timedelta(days=n) >= self.files.late_four_from_day
            }
            days = [*days, *sorted(late_days)]
        dates = [day.isoformat() for day in days]
        scopes = (
            FOUR_DOCUMENT_SCHEDULE_INTERFACES
            if self.files.four_documents
            else DAILY_CACHE_INTERFACES
        )
        if self.files.senior_approval_ref:
            scopes |= SENIOR_CACHE_INTERFACES
        if self.files.clinical_consult:
            scopes |= CONSULT_CACHE
        units = (
            self.repository.latest_daily_cache_units(dates)
            if scopes == DAILY_CACHE_INTERFACES
            else self.repository.latest_daily_cache_units(dates, tuple(sorted(scopes)))
        )
        for day in days:
            policy = self.files.visit_index
            if policy and day.isoformat() < policy.first_discharge_day:
                continue
            request = ready_request(
                units, day, today, four_documents=self.files.four_documents, scheduled=True
            )
            if request:
                plan = request["daily_dual_evidence"]
                if day in late_days:
                    plan["late_four"] = True
                if policy:
                    plan["binding_policy_sha256"] = self.files.roster_digest(day)
                scope = binding_scope(request)
                if not policy:
                    plan["binding_sha256"] = freeze_binding_snapshot(self.files, scope)
                validate_request(request)
                key = "daily-dual:" + scope
                if self.files.discharge_roster:
                    try:
                        policy = self.files.visit_index
                        if policy and policy.target == "isolated":
                            # 已还原的正式旧任务保留原始证据。仅允许 target 这一项差异。
                            self.repository.enqueue_discharge_roster(
                                request, restored_policy=replace(policy, target="formal").digest()
                            )
                        else:
                            self.repository.enqueue_discharge_roster(request)
                    except ControlError as exc:
                        if exc.code != "discharge_roster_deferred":
                            raise
                        detail = {
                            "day": day.isoformat(),
                            "code": exc.code,
                            "location": exc.location,
                        }
                        result.setdefault("errors", []).append(detail)
                        logging.getLogger(__name__).warning(
                            "four-document schedule deferred %s", detail
                        )
                else:
                    self.repository.submit(request, "scheduler", key, source="schedule")
            if self.files.senior_approval_ref and day not in late_days:
                senior = ready_request(units, day, today, senior=True)
                if senior:
                    senior["daily_dual_evidence"]["binding_policy_sha256"] = (
                        self.files.senior_policy_digest()
                    )
                    validate_request(senior)
                    key = "senior-directory:" + binding_scope(senior)
                    self.repository.submit(senior, "scheduler", key, source="schedule")
            if self.files.rx_from_day and day >= self.files.rx_from_day and day not in late_days:
                rx = ready_request(units, day, today, rx=True)
                if rx:
                    rx["daily_dual_evidence"]["binding_policy_sha256"] = self.files.rx_digest()
                    validate_request(rx)
                    self.repository.submit(
                        rx, "scheduler", "clinical-rx:" + binding_scope(rx), source="schedule"
                    )
            if self.files.clinical_consult and day not in late_days:
                consult = ready_request(units, day, today, consult=True)
                if consult:
                    consult["daily_dual_evidence"]["binding_policy_sha256"] = (
                        self.files.consult_policy_digest()
                    )
                    validate_request(consult)
                    self.repository.submit(
                        consult,
                        "scheduler",
                        "clinical-consult:" + binding_scope(consult),
                        source="schedule",
                    )
        return result


def execute_daily(job, files, binding):
    from medqc_ingest.control.runner import UnitFailure

    if job["source"] != "schedule" or files is None or binding is None or not binding.enabled:
        raise ControlError("configuration_error", "daily_dual_binding_disabled", 503)
    validate_request(job["request"])
    plan = job["request"]["daily_dual_evidence"]
    four_documents = plan.get("four_documents") is True
    if plan.get("late_four") and (
        not files.late_four_from_day
        or not files.discharge_roster
        or plan.get("roster_mode") != "mr_and_discharge"
        or date.fromisoformat(job["request"]["start_date"]) < files.late_four_from_day
    ):
        raise ControlError("configuration_error", "late_four_disabled", 503)
    if four_documents and not files.four_documents:
        raise ControlError("configuration_error", "daily_dual_four_documents_disabled", 503)
    if "roster_mode" in plan and not files.discharge_roster:
        raise ControlError("configuration_error", "daily_dual_discharge_roster_disabled", 503)
    policy = files.visit_index
    if job["request"]["interfaces"] == [RX_INTERFACE]:
        from medqc_ingest.clinical_rx import followup_rx

        if (
            not policy
            or not files.rx_from_day
            or not files.discharge_roster
            or plan["binding_policy_sha256"] != files.rx_digest()
            or date.fromisoformat(job["request"]["start_date"]) < files.rx_from_day
        ):
            raise ControlError("configuration_error", "rx_policy_changed", 503)
        return followup_rx(job, files, binding)
    if job["request"]["interfaces"] == [SENIOR_INTERFACE]:
        from medqc_ingest.senior_time_followup import followup_senior

        if (
            not files.senior_approval_ref
            or not policy
            or plan["binding_policy_sha256"] != files.senior_policy_digest()
            or job["request"]["start_date"] < policy.first_discharge_day
        ):
            raise ControlError("configuration_error", "senior_directory_policy_changed", 503)
        return followup_senior(job, files, binding)
    if job["request"]["interfaces"] == [CONSULT_INTERFACE]:
        from medqc_ingest.clinical_consult import followup_consult

        if (
            not files.clinical_consult
            or not policy
            or plan["binding_policy_sha256"] != files.consult_policy_digest()
            or job["request"]["start_date"] < policy.first_discharge_day
        ):
            raise ControlError("configuration_error", "consult_policy_changed", 503)
        return followup_consult(job, files, binding)
    if plan.get("binding_policy_sha256") != files.roster_digest(
        date.fromisoformat(job["request"]["start_date"])
    ) or (policy and job["request"]["start_date"] < policy.first_discharge_day):
        raise ControlError("configuration_error", "four_visit_index_policy_changed", 503)
    try:
        counts = followup(
            binding,
            date.fromisoformat(job["request"]["start_date"]),
            date.fromisoformat(plan["observation"]),
            plan["dependencies"],
            files,
            str(UUID(job["job_id"])),
            binding_scope(job["request"]),
            plan.get("binding_sha256"),
            four_documents=four_documents,
            **({"roster_mode": plan["roster_mode"]} if "roster_mode" in plan else {}),
        )
    except IngestError as error:
        raise UnitFailure(
            error.kind,
            error.location,
            result={
                "error_kind": error.kind,
                "error_location": error.location,
            },
        ) from None
    return {"counts": counts}
