"""199列真实结构合同；元数据确认不等于病例、类型、生命周期或时间语义批准。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from medqc_ingest.clinical_daily import COLUMNS, require
from medqc_ingest.clinical_primary import KINDS, SURGERY_FIELDS, PrimaryContract
from medqc_ingest.domain import canonical_json, denormalize

REVISION = "clinical-primary-real-fields-v2"
METADATA_SHA256 = "c72892a31b427ad825173e29d581026510f24b4c2de43f3e9f87b02eb45c1e69"


def metadata_document() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "contracts/clinical-primary-real-fields-v2.json"
    if not path.is_file():
        path = Path(__file__).parent / "control/contracts/clinical-primary-real-fields-v2.json"
    content = path.read_bytes()
    require(hashlib.sha256(content).hexdigest() == METADATA_SHA256, "clinical_real_metadata_hash")
    value = json.loads(content)
    require(
        value["revision"] == REVISION and set(value["tables"]) == set(KINDS),
        "clinical_real_metadata_scope",
    )
    return value


def _mappings(table: str) -> tuple[tuple[str, str], ...]:
    fields = (*COLUMNS[:-1], *SURGERY_FIELDS) if table == "surgery_record" else COLUMNS[:-1]
    aliases = {"modified_time": "last_modified_time", "source_status": "document_status"}
    return tuple((field, aliases.get(field, field)) for field in fields)


@dataclass(frozen=True)
class MetadataContract(PrimaryContract):
    metadata_json: str = ""
    # 原值JSON、准入动作及依据均显式给出；不从0/1推断有效或删除。
    lifecycle_approvals: tuple[tuple[str, str, str, str], ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        expected = metadata_document()["tables"][self.table]
        require(self.metadata_json == canonical_json(expected), "clinical_real_metadata_contract")
        require(
            self.columns == tuple(c["name"] for c in expected["columns"]), "clinical_real_columns"
        )
        require(self.mappings == _mappings(self.table), "clinical_real_mapping_roles")
        require(
            len({(f, v) for f, v, _, _ in self.lifecycle_approvals})
            == len(self.lifecycle_approvals),
            "clinical_lifecycle_duplicate_approval",
        )
        for field, encoded, action, evidence in self.lifecycle_approvals:
            require(
                field == "is_deleted" and action in {"USABLE", "HOLD"},
                "clinical_lifecycle_approval_scope",
            )
            require(
                bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", evidence)),
                "clinical_lifecycle_approval_evidence",
            )
            require(encoded in {'"0"', '"1"'}, "clinical_lifecycle_approval_native_type")

    @property
    def native_primary_key(self) -> tuple[str, ...]:
        return tuple(json.loads(self.metadata_json)["native_primary_key"])

    def validate_native_metadata(self, connection: Any) -> None:
        expected = json.loads(self.metadata_json)
        with connection.cursor() as q:
            q.execute(
                "SELECT a.attname,format_type(a.atttypid,a.atttypmod),NOT a.attnotnull "
                "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s "
                "AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum",
                (self.schema, self.table),
            )
            require(
                q.fetchall()
                == [(r["name"], r["formatted_type"], r["nullable"]) for r in expected["columns"]],
                "clinical_real_source_structure_drift",
            )
            q.execute(
                "SELECT a.attname FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL "
                "unnest(k.conkey) WITH ORDINALITY x(attnum,ord) JOIN pg_attribute a "
                "ON a.attrelid=c.oid AND a.attnum=x.attnum WHERE n.nspname=%s "
                "AND c.relname=%s AND k.contype='p' ORDER BY x.ord",
                (self.schema, self.table),
            )
            require(
                tuple(r[0] for r in q.fetchall()) == self.native_primary_key,
                "clinical_real_source_primary_key_drift",
            )

    def lifecycle_admission(self, original: dict[str, Any]) -> dict[str, str]:
        native = dict(zip(original["columns"], original["values"], strict=True))
        value = native.get("is_deleted")
        require(
            type(value) is str and value in {"0", "1"},
            "clinical_is_deleted_native_type_unconfirmed",
        )
        matched = [
            (action, proof)
            for field, encoded, action, proof in self.lifecycle_approvals
            if field == "is_deleted" and encoded == canonical_json(value)
        ]
        require(len(matched) == 1, "clinical_is_deleted_semantics_unconfirmed")
        return {
            "field": "is_deleted",
            "raw_value": value,
            "action": matched[0][0],
            "evidence": matched[0][1],
        }

    def validate_lifecycle(self, original: dict[str, Any]) -> None:
        self.lifecycle_admission(original)

    def material_metadata(self, native: dict[str, Any]) -> dict[str, Any]:
        meta = json.loads(self.metadata_json)
        times = {}
        for column in meta["columns"]:
            if not column["formatted_type"].startswith(("timestamp", "date")):
                continue
            name = column["name"]
            value = denormalize(native[name])
            if isinstance(value, (datetime, date)):
                value = value.isoformat()
            require(value is None or isinstance(value, str), "clinical_source_time_type")
            times[name] = {
                "value": value,
                "pg_type": column["formatted_type"],
                "comment": column["comment"],
                "role_evidence": "COMMENT_CONFIRMED" if column["comment"] else "UNCONFIRMED",
                "business_semantics_approved": False,
            }
        original = {"columns": self.columns, "values": [native[n] for n in self.columns]}
        return {
            "source_metadata_revision": REVISION,
            "source_metadata_sha256": METADATA_SHA256,
            "native_primary_key": {k: denormalize(native[k]) for k in self.native_primary_key},
            "source_times": times,
            "time_role_status": dict.fromkeys(
                (
                    "record_time",
                    "submit_time",
                    "modified_time",
                    "surgery_begin_time",
                    "surgery_end_time",
                ),
                "UNCONFIRMED",
            ),
            "lifecycle_admission": self.lifecycle_admission(original),
        }


def real_contracts() -> dict[str, MetadataContract]:
    tables = metadata_document()["tables"]
    return {
        kind: MetadataContract(
            tuple(r["name"] for r in tables[kind]["columns"]),
            _mappings(kind),
            table=kind,
            metadata_json=canonical_json(tables[kind]),
        )
        for kind in KINDS
    }
