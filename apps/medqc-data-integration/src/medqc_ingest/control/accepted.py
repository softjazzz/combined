"""人工验收专用目录；不修改默认生产目录，不开放增量或调度。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from medqc_ingest.control.models import ControlError
from medqc_ingest.control.profiles import Profile, ProfileCatalog
from medqc_ingest.domain import DerivedDocumentId, FieldMapping, InterfaceSpec, PublishSpec
from medqc_ingest.safecheck import FIELDS, NAME, REVISION as SAFECHECK_REVISION

PROFILE = "accepted_manual"
CONTRACT_SHA = "dd8c921621f39febc62590278a9a0d053309bb68e1531ba5b5c413d7dc3d3ce8"
ANESTHESIA_REVISION = "discharge-time-v1+anesthesia-method-v1"
DISCHARGE_TIME_REVISION = "discharge-time-v1"
EXAM_REVISION = DISCHARGE_TIME_REVISION + "+exam-order-v1"
LAB_REVISION = DISCHARGE_TIME_REVISION + "+lab-times-v1"
BOTH_REVISION = EXAM_REVISION + "+lab-times-v1"
UNIFIED_REVISION = BOTH_REVISION + "+anesthesia-method-v1"
SUPPLY_OVERLAYS = {
    UNIFIED_REVISION: ("web.exam_item_report", "web.labtest_master"),
    EXAM_REVISION: ("web.exam_item_report",),
    LAB_REVISION: ("web.labtest_master",),
    BOTH_REVISION: ("web.exam_item_report", "web.labtest_master"),
}
OVERLAY_REVISIONS = (DISCHARGE_TIME_REVISION, ANESTHESIA_REVISION, SAFECHECK_REVISION, *SUPPLY_OVERLAYS)
DISCHARGE_TIME_CONTRACT_SHA = "8d5e6c419be9d76a1652cde3b6b94291d6892ba7ff90945608b773a3895231bd"
INGEST = "medqc_remaining_ingest_20261102111152"
CDM = "medqc_remaining_cdm_20261102111152"
REVISION = "20261102_000059"
FINANCIAL = frozenset(
    {
        "web.inpat_bill_item",
        "web.mr_cost",
        "web.medical_insurance_settlement_cost",
        "web.medical_insurance_settlement",
    }
)


def contract_path(projection_revision: str = "baseline") -> Path:
    if projection_revision not in {"baseline", *OVERLAY_REVISIONS}:
        raise ControlError("configuration_error", "accepted_projection_revision", 503)
    name = (
        "accepted-manual-discharge-time-v2.json"
        if projection_revision in OVERLAY_REVISIONS
        else "accepted-manual-contract.json"
    )
    root = Path(__file__).resolve().parents[3] / "contracts" / name
    return (
        root
        if root.is_file()
        else Path(__file__).parent / "contracts" / name
    )


class AcceptedManualCatalog(ProfileCatalog):
    """只由独立验收入口显式装配，不影响原core13/periop13权限。"""

    def __init__(self, path: Path | None = None, *, projection_revision: str = "baseline") -> None:
        selected_path = contract_path(projection_revision)
        expected_hash = (
            DISCHARGE_TIME_CONTRACT_SHA
            if projection_revision in OVERLAY_REVISIONS
            else CONTRACT_SHA
        )
        body = (path or selected_path).read_bytes()
        if hashlib.sha256(body).hexdigest() != expected_hash:
            raise ControlError("configuration_error", "accepted_contract_hash", 503)
        self.document: dict[str, Any] = json.loads(body)
        if projection_revision in OVERLAY_REVISIONS:
            overlay = self.document
            baseline = contract_path().read_bytes()
            if (hashlib.sha256(baseline).hexdigest() != CONTRACT_SHA
                    or overlay["based_on_contract_sha256"] != CONTRACT_SHA):
                raise ControlError("configuration_error", "accepted_contract_hash", 503)
            self.document = json.loads(baseline)
            self.document.update(
                version=overlay["version"], projection_revision=projection_revision,
                projection_validation="local_only_not_server_validated",
            )
            item = next(i for i in self.document["interfaces"] if i["name"] == overlay["interface"])
            mappings = item["publish"]["mappings"]
            index = next(n for n, m in enumerate(mappings) if m["target"] == "discharge_date")
            mappings.insert(index + 1, overlay["add_mapping"])
            item["publish"]["required_columns"].append("discharge_time")
            item["evidence_version"] += ";projection:" + DISCHARGE_TIME_REVISION
            safecheck = projection_revision == SAFECHECK_REVISION
            if safecheck:
                projection_revision = UNIFIED_REVISION
            if projection_revision in (ANESTHESIA_REVISION, UNIFIED_REVISION):
                # 保留冻结的四十接口与出院时间投影，仅变更麻醉单的目标合同。
                self.document["version"] += "+anesthesia-method-v1"
                anesthesia = next(x for x in self.document["interfaces"]
                                  if x["name"] == "web.anesthesia_record")
                field = "anesthesia_method"
                if field not in anesthesia["source_columns"]:
                    raise ControlError("configuration_error", "anesthesia_source_column", 503)
                anesthesia["publish"]["required_columns"].append(field)
                anesthesia["publish"]["mappings"].append(
                    {"source": field, "target": field, "target_type": "text"}
                )
                anesthesia["evidence_version"] += ";projection:anesthesia-method-v1"
            if projection_revision in SUPPLY_OVERLAYS:
                from medqc_ingest.field_restore import ADDITIONS

                self.document["version"] = projection_revision
                for name in SUPPLY_OVERLAYS[projection_revision]:
                    entry = next(x for x in self.document["interfaces"] if x["name"] == name)
                    pub = entry["publish"]
                    for col, kind in ADDITIONS[name].items():
                        if col not in entry["source_columns"] or any(
                            m["target"] == col for m in pub["mappings"]
                        ):
                            raise ControlError("configuration_error", "overlay_column", 503)
                        pub["required_columns"].append(col)
                        pub["mappings"].append({"source": col, "target": col, "target_type": kind})
                    entry["evidence_version"] += ";projection:" + projection_revision
            if safecheck:
                projection_revision = SAFECHECK_REVISION
                self.document["version"] = projection_revision
                entry = next(x for x in self.document["interfaces"] if x["name"] == NAME)
                pub = entry["publish"]
                for col in FIELDS:
                    if col not in entry["source_columns"] or col in pub["required_columns"]:
                        raise ControlError("configuration_error", "safecheck_column", 503)
                    pub["required_columns"].append(col)
                    pub["mappings"].append({"source": col, "target": col, "target_type": "text"})
                entry["evidence_version"] += ";projection:safecheck-v1"
        specs = {}
        for item in self.document["interfaces"]:
            p = item["publish"]
            derived = p["derived_document_id"]
            target = PublishSpec(
                p["schema"],
                p["table"],
                tuple(p["primary_key"]),
                tuple(p["required_columns"]),
                tuple(FieldMapping(**m) for m in p["mappings"]),
                DerivedDocumentId(tuple(derived["source_fields"]), derived["prefix"])
                if derived
                else None,
            )
            specs[item["name"]] = InterfaceSpec(
                item["name"],
                item["procedure"],
                item["argument_count"],
                tuple(item["key_fields"]),
                item["publish_target"],
                tuple(item["source_columns"]),
                item["evidence_version"],
                target,
            )
        if len(specs) != 40 or set(specs) & FINANCIAL:
            raise ControlError("configuration_error", "accepted_contract_scope", 503)
        self.approved = Profile(
            PROFILE, MappingProxyType(specs), True, True, frozenset(), frozenset(), frozenset(),
            projection_revision=projection_revision,
        )

    def get(self, profile_id: str) -> Profile:
        if profile_id != PROFILE:
            raise ControlError("profile_not_found", "accepted_profile", 404)
        return self.approved

    def validate(
        self, profile_id: str, interfaces: Sequence[str], mode: str, origin: str = "manual"
    ) -> Profile:
        profile = self.get(profile_id)
        if mode not in {"dry", "replay", "publish_only"} or origin != "manual":
            raise ControlError("unverified_strategy", "accepted_manual_only")
        if (
            not interfaces
            or len(interfaces) != len(set(interfaces))
            or not set(interfaces) <= set(profile.specs)
        ):
            raise ControlError("interface_not_allowed", "accepted_interface")
        return profile

    def source_contract(self, profile_id: str, interface_name: str) -> dict[str, Any] | None:
        self.resolve_spec(profile_id, interface_name)
        return None

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "profile": PROFILE,
                "interfaces": sorted(self.approved.specs),
                "scheduled_approved": False,
                "incremental_approved": False,
            }
        ]
