"""阶段小结单日候选目录；没有注册到生产API或任何自动调度入口。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from types import MappingProxyType

from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.pipeline import PipelineExecutor
from medqc_ingest.control.profiles import Profile, ProfileCatalog
from medqc_ingest.domain import FieldMapping, InterfaceSpec, PublishSpec

PROFILE = "summary_record_candidate"
INTERFACE = "web.summary_record"
REVISION = "summary-record-v1:delivery-1"
CONTRACT_SHA256 = "34090a1736da32f7f879f95b7fa96ad3219d31e817cabd99173dbe6bb1d846ab"


def load_spec(path: Path | None = None) -> InterfaceSpec:
    if path is None:
        path = Path(__file__).resolve().parents[2] / "contracts/summary-record-candidate-v1.json"
        if not path.is_file():
            path = Path(__file__).parent / "control/contracts/summary-record-candidate-v1.json"
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != CONTRACT_SHA256:
        raise ControlError("configuration_error", "summary_contract_hash", 503)
    document = json.loads(content)
    mappings = tuple(FieldMapping(**m) for m in document["field_mappings"])
    keys = tuple(document["key_fields"])
    return InterfaceSpec(
        INTERFACE,
        INTERFACE,
        1,
        keys,
        "cdm.summary_record",
        tuple(document["source_columns"]),
        "summary-candidate-v1;contract:" + CONTRACT_SHA256,
        PublishSpec("cdm", "summary_record", keys, tuple(m.target for m in mappings), mappings),
    )


class SummaryCandidateCatalog(ProfileCatalog):
    """仅由限定验收入口显式装配；构造默认值不能开启生产接口。"""

    def __init__(self, *, approved_date: date | None = None, approval: str | None = None):
        if (approved_date is not None or approval is not None) and (
            type(approved_date) is not date
            or not isinstance(approval, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", approval)
        ):
            raise ControlError("configuration_error", "summary_approval_required")
        self.approved_date, self.approval = approved_date, approval
        spec = load_spec()
        enabled = approved_date is not None
        self.profile = Profile(
            PROFILE,
            MappingProxyType({INTERFACE: spec}),
            enabled,
            enabled,
            frozenset(),
            frozenset(),
            frozenset(),
            projection_revision=REVISION,
        )

    def get(self, profile_id):
        if profile_id != PROFILE:
            raise ControlError("profile_not_found", "summary_profile", 404)
        return self.profile

    def validate(self, profile_id, interfaces, mode, origin="manual"):
        profile = self.get(profile_id)
        if not profile.enabled:
            raise ControlError("profile_disabled", "summary_candidate_disabled", 409)
        if (
            not isinstance(interfaces, (list, tuple))
            or list(interfaces) != [INTERFACE]
            or mode not in {"dry", "replay"}
            or origin != "manual"
        ):
            raise ControlError("interface_not_allowed", "summary_single_manual_source")
        return profile

    def source_contract(self, profile_id, interface_name):
        self.resolve_spec(profile_id, interface_name)
        return None

    def describe(self):
        return [
            {
                "profile": PROFILE,
                "enabled": self.profile.enabled,
                "interfaces": [INTERFACE],
                "scheduled_approved": False,
                "incremental_approved": False,
                "date_semantics": "UNCONFIRMED",
            }
        ]

    def check_request(self, request):
        if not isinstance(request, dict):
            raise ControlError("invalid_job_request", "summary_request_shape")
        self.validate(request.get("profile"), request.get("interfaces", []), request.get("mode"))
        day = self.approved_date.isoformat() if self.approved_date else None
        if (
            day is None
            or type(request.get("plan_version")) is not int
            or request.get("plan_version") != 2
            or request.get("start_date") != day
            or request.get("end_date") != day
            or "cohort_id" in request
            or "cohort_sha256" in request
        ):
            raise ControlError("invalid_job_request", "summary_single_date_plan_v2")


class SummaryCandidateAdmission(AdmissionService):
    def prepare(self, payload, actor, origin="manual"):
        self.catalog.check_request(payload)
        return super().prepare(payload, actor, origin)


class SummaryCandidateExecutor(PipelineExecutor):
    def execute(self, job, unit):
        self.catalog.check_request(job["request"])
        binding = self.bindings.get(PROFILE)
        if (
            unit.get("interface_name") != INTERFACE
            or unit.get("source_date") != self.catalog.approved_date.isoformat()
            or binding is None
            or binding.delivery_revision != REVISION
        ):
            raise ControlError("configuration_error", "summary_dated_delivery_required")
        production_pair = (
            binding.ingest.database == "medqc_sync_ingest"
            and binding.cdm.database == "medqc_sync_cdm"
            and binding.ingest.port == binding.cdm.port == 5432
        )
        synthetic_pair = (
            re.fullmatch(r"delivery_ingest_[a-f0-9]{12}", binding.ingest.database)
            and re.fullmatch(r"delivery_cdm_[a-f0-9]{12}", binding.cdm.database)
            and binding.ingest.port == binding.cdm.port != 5432
        )
        if not (
            binding.ingest.host == binding.cdm.host == "127.0.0.1"
            and (production_pair or synthetic_pair)
        ):
            raise ControlError("configuration_error", "summary_independent_databases_required")
        if unit.get("phase") == "publish":
            batches = job.get("_dependency_batches")
            if (
                not isinstance(batches, list)
                or len(batches) != 1
                or type(batches[0]) is not int
                or batches[0] <= 0
            ):
                raise ControlError("configuration_error", "summary_one_extract_batch_required")
        return super().execute(job, unit)
