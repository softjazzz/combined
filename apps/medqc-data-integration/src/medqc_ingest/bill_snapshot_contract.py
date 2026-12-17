"""住院费用明细的本地快照合同，不授权Caché调用或自动增量。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from medqc_ingest.domain import (
    ErrorKind,
    FieldMapping,
    IngestError,
    InterfaceSpec,
    PublishSpec,
    canonical_json,
    schema_signature,
    sha256_hex,
)
from medqc_ingest.remaining_contracts import validate_target_keys

PROFILE = "bill-item-local-snapshot-v1"
INTERFACE = "web.inpat_bill_item"
CONTRACT_SHA256 = "ce76c82cadf7c61598ad1ef89b473c7c2ac46855bbbec447195dcf7a9100ca07"
SCHEMA_HASH = "780651464ed8e2b20d625f7c1585c022b4ae19c515cd3a1f4d7d63ff9f2be987"
EXPECTED_ROWS = 36887
RAW_KEYS = ("institute_id", "patient_id", "visit_id", "receipt_id", "bill_item_id")
TARGET_KEYS = ("institute_id", "patient_id", "visit_id", "bill_item_id")


def _require(condition: bool, location: str) -> None:
    if not condition:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, location)


def default_contract_path() -> Path:
    development = Path(__file__).resolve().parents[2] / "contracts/bill-item-snapshot-contract.json"
    return (
        development
        if development.is_file()
        else Path(__file__).parent / "control/contracts/bill-item-snapshot-contract.json"
    )


def load_contract(path: Path | None = None) -> tuple[dict[str, Any], InterfaceSpec]:
    """加载候选规格；ready仅说明结构已冻结，不代表快照键已验证。"""
    try:
        content = (path or default_contract_path()).read_bytes()
        _require(
            hashlib.sha256(content).hexdigest() == CONTRACT_SHA256,
            "bill_snapshot_frozen_contract_hash",
        )
        document: dict[str, Any] = json.loads(content)
    except IngestError:
        raise
    except (OSError, ValueError, TypeError):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "bill_snapshot_contract_read") from None
    item = document["interface"]
    columns = tuple(item["source_columns"])
    _require(
        document["contract_version"] == PROFILE
        and document["expected_total_rows"] == EXPECTED_ROWS
        and document["policy"]["local_snapshots_only"] is True
        and document["policy"]["cache_access_allowed"] is False
        and document["policy"]["create_databases"] is False
        and item["interface"] == INTERFACE
        and item["argument_count"] == 2
        and len(columns) == len(set(columns)) == 52
        and columns == tuple(item["ordered_source_columns"])
        and schema_signature(columns)[0] == item["schema_hash"] == SCHEMA_HASH
        and tuple(item["raw_key_fields"]) == RAW_KEYS
        and tuple(item["target_primary_key"]) == TARGET_KEYS
        and set(RAW_KEYS) <= set(columns)
        and item["publish_target"] == "cdm.inpat_bill_item"
        and item["derived_document_id"] is None,
        "bill_snapshot_contract_shape",
    )
    mappings = tuple(
        FieldMapping(m["source"], m["target"], m["target_type"]) for m in item["mappings"]
    )
    _require(
        len(mappings) == len({m.target for m in mappings}) == 33
        and all(m.source in columns for m in mappings)
        and all(m.target_type in {"text", "datetime"} for m in mappings)
        and set(TARGET_KEYS) <= {m.target for m in mappings},
        "bill_snapshot_mapping_contract",
    )
    publish = PublishSpec(
        "cdm", "inpat_bill_item", TARGET_KEYS, tuple(item["required_target_columns"]), mappings
    )
    spec = InterfaceSpec(
        INTERFACE,
        INTERFACE,
        2,
        RAW_KEYS,
        "cdm.inpat_bill_item",
        columns,
        PROFILE + ";contract:" + sha256_hex(canonical_json(item)),
        publish,
    )
    return document, spec


def load_profile(path: Path | None = None) -> tuple[dict[str, Any], dict[str, InterfaceSpec]]:
    document, spec = load_contract(path)
    return document, {INTERFACE: spec}


def resolve_spec(path: Path | None = None) -> InterfaceSpec:
    return load_contract(path)[1]


def validate_snapshot_evidence(
    stages: Sequence[Mapping[str, Any]], path: Path | None = None
) -> int:
    """校验仅指定三个已完整归档的快照，不替代逐行payload和键检查。

    输入为execution-stages中各result对象。必须恰好三个，日期、批次ID、
    列顺序、行数、哈希及内容指纹全部匹配；不会查询源或数据库。
    """
    contract, spec = load_contract(path)
    expected = {window["date"]: window for window in contract["expected_windows"]}
    _require(len(stages) == len(expected) == 3, "bill_snapshot_evidence_count")
    seen: set[str] = set()
    for actual in stages:
        day = actual.get("date")
        _require(isinstance(day, str) and day in expected, "bill_snapshot_evidence_date")
        assert isinstance(day, str)
        _require(day not in seen, "bill_snapshot_duplicate_window")
        seen.add(day)
        window = expected[day]
        _require(
            actual.get("interface") == INTERFACE
            and actual.get("complete") is True
            and actual.get("status") == "captured"
            and actual.get("inspection_batch_id") == window["inspection_batch_id"]
            and actual.get("rows") == window["rows"]
            and tuple(actual.get("columns", ())) == spec.source_columns
            and actual.get("schema_hash") == SCHEMA_HASH
            and actual.get("snapshot_fingerprint") == window["snapshot_fingerprint"],
            "bill_snapshot_evidence_mismatch",
        )
        result_sets = actual.get("result_sets", ())
        _require(
            len(result_sets) == 1
            and tuple(result_sets[0].get("columns", ())) == spec.source_columns
            and result_sets[0].get("rows") == window["rows"]
            and result_sets[0].get("schema_hash") == SCHEMA_HASH,
            "bill_snapshot_resultset_mismatch",
        )
    return EXPECTED_ROWS


def validate_snapshot_keys(
    spec: InterfaceSpec,
    payloads: Iterable[Mapping[str, Any]],
    completed_at: datetime,
) -> int:
    """全部快照共36887行的键闸门；提交前调用，碰撞不得挑一条覆盖。

    目标键比raw候选少receipt_id，故即使raw键唯一，也必须独立检查目标键。
    此函数仅返回校验计数，不写raw/CDM、不解释金额代码、不生成临床键。
    """
    frozen = resolve_spec()
    _require(spec == frozen, "bill_snapshot_spec_mismatch")

    def checked_rows() -> Iterable[Mapping[str, Any]]:
        expected_columns = set(spec.source_columns)
        for payload in payloads:
            _require(
                set(payload) == expected_columns
                and all(value is None or isinstance(value, str) for value in payload.values()),
                "bill_snapshot_payload_shape",
            )
            yield payload

    count = validate_target_keys(spec, checked_rows(), completed_at)
    _require(count == EXPECTED_ROWS, "bill_snapshot_incomplete_row_count")
    return count
