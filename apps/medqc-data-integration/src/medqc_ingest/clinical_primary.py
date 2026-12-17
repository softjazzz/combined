"""四类文书clinical优先候选合同；不注册生产profile，不改变旧v3选择语义。"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any

from medqc_ingest.clinical_daily import COLUMNS, KEYS, ClinicalContract, require
from medqc_ingest.daily_materials import denormalize, digest
from medqc_ingest.domain import FieldMapping, InterfaceSpec, PublishSpec

CONTRACT = "clinical-primary-four-v1"
KINDS = ("daily_course_record", "presurg_summary", "surgery_record", "postsurg_firstcourse_record")
SURGERY_FIELDS = ("surgery_process", "surgery_begin_time", "surgery_end_time")
TARGETS = {
    "daily_course_record": "clinical_daily_current",
    **{k: "clinical_" + k + "_current" for k in KINDS[1:]},
}


@dataclass(frozen=True)
class PrimaryContract(ClinicalContract):
    """原生字段逐列显式映射；源端审批不由表名或示例代替。"""

    @property
    def output_columns(self) -> tuple[str, ...]:
        return (
            (*COLUMNS[:-1], *SURGERY_FIELDS, "source_payload")
            if self.table == "surgery_record"
            else COLUMNS
        )

    @property
    def body_field(self) -> str:
        return "surgery_process" if self.table == "surgery_record" else "record_content"

    def __post_init__(self) -> None:
        require(self.schema == "public" and self.table in KINDS, "primary_document_scope")
        require(
            bool(self.columns) and len(set(self.columns)) == len(self.columns), "primary_columns"
        )
        require(
            all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", n) for n in self.columns),
            "primary_column_identifier",
        )
        require("record_status" in self.columns, "clinical_record_status_capture_required")
        require(
            "is_deleted" not in self.columns or callable(getattr(self, "validate_lifecycle", None)),
            "clinical_is_deleted_contract_required",
        )
        fields = dict(self.mappings)
        require(
            len(fields) == len(self.mappings) and set(fields) == set(self.output_columns[:-1]),
            "primary_mapping_fields",
        )
        require(
            all(fields[k] in self.columns for k in (*KEYS, self.body_field)),
            "primary_key_body_mapping",
        )
        require(
            all(v is None or v in self.columns for v in fields.values()), "primary_mapping_source"
        )
        require(len({fields[k] for k in KEYS}) == 4, "primary_distinct_keys")

    @property
    def digest(self) -> str:
        return digest({"contract": CONTRACT, **asdict(self)})

    @property
    def spec(self) -> InterfaceSpec:
        name = "clinical.public." + self.table
        columns = self.output_columns
        return InterfaceSpec(
            name,
            name,
            1,
            KEYS,
            "sync_material." + TARGETS[self.table],
            columns,
            CONTRACT + ":" + self.digest,
            PublishSpec(
                "sync_material",
                TARGETS[self.table],
                KEYS,
                columns,
                tuple(FieldMapping(n, n, "text") for n in columns),
            ),
        )

    def refresh_publication(self, *args: Any, **kwargs: Any) -> None:
        from medqc_ingest.primary_store import refresh_publication

        refresh_publication(*args, **kwargs)


@dataclass(frozen=True)
class PrimaryPolicy:
    canonical_case: tuple[str, str, str]
    native_cases: tuple[tuple[str, str, str, str], ...]
    approval_id: str
    mapping_version: str
    approved_types: tuple[str, ...] = ()
    shared_document_ids: tuple[str, ...] = ()
    status_rules: tuple[tuple[str, str | None, str], ...] = ()
    lifecycle_null_approved: bool = False

    def validate(self) -> None:
        require(
            len(self.canonical_case) == 3
            and all(isinstance(v, str) and v.strip() for v in self.canonical_case),
            "primary_canonical_case",
        )
        require(
            bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.approval_id))
            and bool(self.mapping_version),
            "primary_approval_required",
        )
        require(
            1 <= len(self.native_cases) <= 2
            and len({c[0] for c in self.native_cases}) == len(self.native_cases),
            "primary_single_case_per_source",
        )
        require(
            all(
                len(c) == 4
                and c[0] in {"cache", "clinical"}
                and all(isinstance(v, str) and v.strip() for v in c[1:])
                for c in self.native_cases
            ),
            "primary_native_binding",
        )
        require(
            set(self.approved_types) <= set(KINDS) and set(self.shared_document_ids) <= set(KINDS),
            "primary_approved_types",
        )
        require(
            len({(s, v) for s, v, _ in self.status_rules}) == len(self.status_rules),
            "primary_duplicate_status_rule",
        )
        require(
            all(
                s in {"cache", "clinical"}
                and (v is None or isinstance(v, str))
                and a in {"USABLE", "HOLD"}
                for s, v, a in self.status_rules
            ),
            "primary_status_rules",
        )
        require(type(self.lifecycle_null_approved) is bool, "primary_null_lifecycle_approval")

    @property
    def policy_hash(self) -> str:
        self.validate()
        return digest({"contract": CONTRACT, **asdict(self)})

    @property
    def case_id(self) -> str:
        return digest([CONTRACT, self.canonical_case])

    def health_case_id(self, kind: str) -> str:
        return digest([self.case_id, kind])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrimaryPolicy:
        values = dict(data)
        for key in (
            "canonical_case",
            "native_cases",
            "approved_types",
            "shared_document_ids",
            "status_rules",
        ):
            values[key] = tuple(tuple(v) if isinstance(v, list) else v for v in values.get(key, []))
        result = cls(**values)
        result.validate()
        return result


def make_material(
    source: str,
    kind: str,
    raw: dict[str, Any],
    reference: dict[str, Any],
    target: dict[str, Any],
    contract: PrimaryContract | None = None,
) -> dict[str, Any]:
    require(source in {"clinical", "cache"} and kind in KINDS, "primary_material_scope")
    expected = ("clinical.public." if source == "clinical" else "web.") + kind
    require(
        reference.get("interface") == expected and reference.get("source_namespace") == source,
        "primary_material_reference",
    )
    fields = {k: denormalize(v) for k, v in raw.items()}
    key = [fields.get(k) for k in KEYS]
    require(all(isinstance(v, str) and v.strip() for v in key), "primary_material_key")
    native = fields
    if source == "clinical":
        require(contract is not None and contract.table == kind, "primary_native_contract")
        original = json.loads(fields["source_payload"])
        require(
            original["columns"] == list(contract.columns)
            and len(original["values"]) == len(contract.columns),
            "primary_native_width",
        )
        native = dict(zip(original["columns"], original["values"], strict=True))
    body = fields.get("surgery_process" if kind == "surgery_record" else "record_content")
    require(body is None or isinstance(body, str), "primary_body_scalar")
    times = {
        "record_time": fields.get("record_time" if source == "clinical" else "record_datetime"),
        "submit_time": fields.get("submit_time" if source == "clinical" else "submit_datetime"),
        "modified_time": fields.get(
            "modified_time" if source == "clinical" else "last_modified_datetime"
        ),
        "surgery_begin_time": fields.get(
            "surgery_begin_time" if source == "clinical" else "surgery_begin_datetime"
        ),
        "surgery_end_time": fields.get(
            "surgery_end_time" if source == "clinical" else "surgery_end_datetime"
        ),
    }
    availability = {}
    for name, value in times.items():
        if isinstance(value, (datetime, date)):
            value = value.isoformat()
            times[name] = value
        state = "MISSING"
        if value is not None:
            try:
                parsed = datetime.fromisoformat(value)
                state = (
                    "DATE_ONLY"
                    if "T" not in value and " " not in value
                    else "EXPLICIT_OFFSET"
                    if parsed.tzinfo is not None
                    else "OFFSET_UNCONFIRMED"
                )
            except (ValueError, TypeError):
                state = "UNPARSABLE"
        availability[name] = state
    identity = [source, expected, key]
    value = {
        "version_id": digest([identity, reference]),
        "record_identity": digest(identity),
        "source_namespace": source,
        "document_type": kind,
        "native_key": key,
        "body": body,
        "title": fields.get("document_title"),
        "times": times,
        "time_availability": availability,
        "source_status": fields.get("source_status" if source == "clinical" else "document_status"),
        "record_status": native.get("record_status"),
        "raw_fields": raw,
        "native_fields": native,
        "target_payload": target,
        "publication": reference,
    }
    metadata = getattr(contract, "material_metadata", None)
    if metadata is not None:
        value.update(metadata(native))
    return value


def select_materials(
    policy: PrimaryPolicy, materials: list[dict[str, Any]], health: dict[str, Any]
) -> dict[str, Any]:
    """选整份来源版本；字段不拼接，来源优先不等于证据等价。"""
    policy.validate()
    versions = sorted(materials, key=lambda v: v["version_id"])
    require(
        len({v["record_identity"] for v in versions}) == len(versions),
        "primary_multiple_current_versions",
    )
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for value in versions:
        source, kind = value["source_namespace"], value["document_type"]
        require(
            (source, *value["native_key"][:3]) in policy.native_cases,
            "primary_native_case_not_bound",
        )
        require(kind in KINDS, "primary_document_scope")
        key = (
            (kind, value["native_key"][3])
            if kind in policy.shared_document_ids
            else (kind, source, value["native_key"][3])
        )
        groups.setdefault(key, []).append(value)
    items = []
    statuses = {(s, v): a for s, v, a in policy.status_rules}
    for key, group in sorted(groups.items()):
        kind = key[0]
        record_state = health.get(kind, {}).get("record_lifecycle", {})
        held_ids = (
            set(record_state.get("held_document_ids", []))
            if record_state.get("mode") == "record-hold-v1"
            else set()
        )
        pending = (
            record_state.get("mode") == "record-hold-v1"
            and record_state.get("capture_state") == "PENDING"
        )
        protected = any(
            v["source_namespace"] == "clinical"
            and v.get("lifecycle_admission", {}).get("mode") == "record-hold-v1"
            and (
                v.get("lifecycle_admission", {}).get("action") == "HOLD"
                or v.get("publication_stale")
                or statuses.get(("clinical", v["source_status"])) != "USABLE"
                or not policy.lifecycle_null_approved
            )
            for v in group
        )
        reasons: dict[str, list[str]] = {}
        usable = []
        for value in group:
            issues = []
            source = value["source_namespace"]
            if (pending or protected or value["native_key"][3] in held_ids) and (
                source == "clinical"
                or kind in policy.shared_document_ids
                and kind in policy.approved_types
            ):
                issues.append("DOCUMENT_LIFECYCLE_HELD_OR_STALE")
            if value.get("publication_stale"):
                issues.append("PUBLICATION_STALE")
            if source == "clinical" and kind not in policy.approved_types:
                issues.append("TYPE_UNCONFIRMED")
            # 跨源同号批准只控制分组关联；单源记录仍按原生身份独立准入。
            if statuses.get((source, value["source_status"])) != "USABLE":
                issues.append("STATUS_UNCONFIRMED_OR_HELD")
            if source == "clinical":
                if value.get("lifecycle_admission", {}).get("action", "USABLE") != "USABLE":
                    issues.append("CLINICAL_LIFECYCLE_HELD")
                if value["record_status"] is not None or not policy.lifecycle_null_approved:
                    issues.append("LIFECYCLE_UNCONFIRMED")
                if health.get(kind, {}).get("state", "READY") != "READY":
                    issues.append("CLINICAL_PUBLICATION_UNCONFIRMED")
            if not isinstance(value["body"], str) or not value["body"].strip():
                issues.append("BODY_EMPTY")
            reasons[value["version_id"]] = issues
            if not issues:
                usable.append(value)
        usable.sort(key=lambda v: (v["source_namespace"] != "clinical", v["version_id"]))
        chosen = usable[0] if usable else None
        differences = []
        relation = "SINGLE_SOURCE"
        if len(usable) == 2:
            a, b = usable
            if type(a["body"]) is not type(b["body"]) or a["body"] != b["body"]:
                differences.append("body")
            for field in a["times"]:
                # 无显式时间转换合同：原值比较，NULL/NULL不声明等价。
                if a["times"][field] != b["times"][field]:
                    differences.append(field)
            relation = (
                "VERSION_DIFFERENCE" if differences else "MATCHED_VALUES_NOT_SEMANTIC_EQUIVALENCE"
            )
        elif len(group) == 2:
            relation = "ALTERNATIVE_HELD"
        if kind not in policy.shared_document_ids:
            relation = "UNLINKED"
        if chosen:
            relevant = (
                ("record_time", "surgery_begin_time", "surgery_end_time")
                if kind == "surgery_record"
                else ("record_time",)
            )
            for field in relevant:
                if (
                    chosen["time_availability"][field] != "EXPLICIT_OFFSET"
                    or chosen.get("time_role_status", {}).get(field) == "UNCONFIRMED"
                ) and field not in differences:
                    differences.append(field)
        items.append(
            {
                "document_type": kind,
                "association_key": list(key),
                "selected_version": chosen["version_id"] if chosen else None,
                "selection_reason": "CLINICAL_PRIMARY"
                if chosen and chosen["source_namespace"] == "clinical"
                else "CACHE_FALLBACK"
                if chosen
                else "HELD",
                "relation": relation,
                "uncertain_fields": differences,
                "alternatives": sorted(v["version_id"] for v in group),
                "exclusions": reasons,
            }
        )
    result = {
        "contract": CONTRACT,
        "policy_hash": policy.policy_hash,
        "case_id": policy.case_id,
        "items": items,
        "materials": versions,
        "coverage": health,
        "absence_is_clinical_missing": False,
    }
    return {**result, "selection_id": digest(result)}
