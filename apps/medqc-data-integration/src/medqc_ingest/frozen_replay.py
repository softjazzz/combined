"""仅供独立PG验证的冻结文件源；不连接Caché或clinical，不修改发布门控。"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

from medqc_ingest.clinical_daily import KEYS, ClinicalPgSource, require
from medqc_ingest.domain import canonical_json, normalize, validate_interface_columns
from medqc_ingest.primary_metadata import real_contracts
from medqc_ingest.primary_store import cache_spec


def require_isolated_target(settings: Any, role: str) -> None:
    """重放工具比正式入口更严格：只允许回环非生产测试库。"""
    require(
        role in {"ingest", "cdm"}
        and settings.host == "127.0.0.1"
        and type(settings.port) is int
        and 1024 < settings.port < 65536
        and settings.port != 5432
        and re.fullmatch(r"delivery_" + role + r"_[a-f0-9]{12}", settings.database) is not None,
        "frozen_isolated_target",
    )


class FrozenArchive:
    """不解压ZIP；强制外层哈希、完整内部清单和有界文件读取。"""

    def __init__(self, path: Path, expected_sha256: str):
        require(re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is not None, "frozen_zip_hash")
        require(path.stat().st_size <= 64 * 1024 * 1024, "frozen_zip_budget")
        content = path.read_bytes()
        require(hashlib.sha256(content).hexdigest() == expected_sha256, "frozen_zip_hash")
        # 从已校验的同一字节对象读取，避免再次开路径时被替换。
        from io import BytesIO

        with zipfile.ZipFile(BytesIO(content)) as archive:
            infos = archive.infolist()
            names = [i.filename for i in infos]
            require(len(names) == len(set(names)) and len(names) <= 1000, "frozen_zip_duplicate")
            require(sum(i.file_size for i in infos) <= 64 * 1024 * 1024, "frozen_zip_budget")
            for info in infos:
                name = info.filename
                require(
                    bool(name)
                    and not name.startswith(("/", "\\"))
                    and "\\" not in name
                    and ":" not in name
                    and ".." not in name.split("/")
                    and "" not in name.split("/")
                    and not info.is_dir()
                    and (info.external_attr >> 16) & 0o170000 != 0o120000,
                    "frozen_zip_path",
                )
            self.files = {i.filename: archive.read(i) for i in infos}
        require("CHECKSUMS.txt" in self.files, "frozen_checksums_missing")
        declared = {}
        for line in self.files["CHECKSUMS.txt"].decode("utf-8-sig").splitlines():
            match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(.+)", line)
            require(match is not None, "frozen_checksums_format")
            assert match is not None
            expected, name = match.groups()
            require(name not in declared and name != "CHECKSUMS.txt", "frozen_checksums_duplicate")
            declared[name] = expected.lower()
        require(set(declared) == set(self.files) - {"CHECKSUMS.txt"}, "frozen_checksums_set")
        require(
            all(hashlib.sha256(self.files[n]).hexdigest() == sha for n, sha in declared.items()),
            "frozen_checksums_mismatch",
        )
        self.sha256 = expected_sha256

    def json(self, name: str) -> Any:
        require(name in self.files, "frozen_member_missing")
        return json.loads(self.files[name].decode("utf-8-sig"))


def _columns(value: Any) -> tuple[str, ...]:
    require(isinstance(value, list) and bool(value), "frozen_columns")
    columns = []
    for column in value:
        if isinstance(column, dict):
            column = column.get("name", column.get("column_name"))
        require(isinstance(column, str) and bool(column), "frozen_columns")
        columns.append(column)
    require(len(set(columns)) == len(columns), "frozen_columns_duplicate")
    return tuple(columns)


def _rows(content: bytes, width: int) -> tuple[tuple[Any, ...], ...]:
    result = []
    for ordinal, line in enumerate(content.decode("utf-8-sig").splitlines(), 1):
        require(bool(line.strip()), "frozen_empty_line")
        row = json.loads(line)
        require(type(row.get("ordinal")) is int and row["ordinal"] == ordinal, "frozen_ordinal")
        require(isinstance(row.get("values"), list) and len(row["values"]) == width, "frozen_width")
        result.append(tuple(row["values"]))
        require(len(result) <= 20000, "frozen_row_budget")
    return tuple(result)


@dataclass(frozen=True)
class FrozenRows:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    archive_sha256: str
    member: str
    parameter: str | None = None


def load_cache(path: Path, sha256: str, parameter: str) -> FrozenRows:
    archive = FrozenArchive(path, sha256)
    require(date.fromisoformat(parameter).isoformat() == parameter, "frozen_cache_parameter")
    columns = _columns(archive.json("schema.json")["columns"])
    # 仅允许明确的标题拼写兼容；不按相似字段名猜映射，也不改变原ZIP。
    aliases = {"documenttitle": "document_title"}
    canonical = tuple(aliases.get(n, n) for n in columns)
    validate_interface_columns(cache_spec("daily_course_record"), canonical)
    rows = _rows(archive.files["source-rows.jsonl"], len(columns))
    capture = archive.json("capture.json")
    require(capture.get("param_date", parameter) == parameter, "frozen_capture_parameter")
    require(
        capture.get("interface", "web.daily_course_record") == "web.daily_course_record",
        "frozen_capture_interface",
    )
    require(capture.get("fully_read") is True, "frozen_capture_partial")
    require(
        type(capture.get("rows")) is int and capture["rows"] == len(rows), "frozen_capture_count"
    )
    return FrozenRows(canonical, rows, sha256, "source-rows.jsonl", parameter)


def load_clinical(path: Path, sha256: str) -> tuple[tuple[str, FrozenRows], ...]:
    """读取完整导出；不同版本不得被保留首次观测的导出掩盖。"""
    archive = FrozenArchive(path, sha256)
    contracts = real_contracts()
    units = []
    exported = Counter()
    for member in sorted(archive.files):
        if not member.startswith("units/") or not member.endswith("/source-rows.jsonl"):
            continue
        parent = PurePosixPath(member).parent.as_posix()
        schema = archive.json(parent + "/schema.json")
        columns = _columns(schema["columns"])
        kinds = [k for k, c in contracts.items() if c.columns == columns]
        require(len(kinds) == 1, "frozen_clinical_contract")
        rows = _rows(archive.files[member], len(columns))
        for row in rows:
            exported[canonical_json([columns, row])] += 1
        units.append((kinds[0], FrozenRows(columns, rows, sha256, member)))
    require(bool(units), "frozen_clinical_units_missing")
    capture_rows = archive.json("capture.json")["rows"]
    captures = {r["batch_id"]: r for r in capture_rows}
    require(len(captures) == len(capture_rows), "frozen_capture_duplicate")
    require(
        all(r.get("fully_read") is True for r in capture_rows),
        "frozen_clinical_capture_partial",
    )
    observed = set()
    counts = Counter()
    for row in archive.json("observation.json")["rows"]:
        require(row["batch_id"] in captures, "frozen_observation_capture_missing")
        counts[row["batch_id"]] += 1
        require(row["ordinal"] == counts[row["batch_id"]], "frozen_ordinal")
        columns = _columns(captures[row["batch_id"]]["column_names"])
        require(len(row["values_json"]) == len(columns), "frozen_width")
        observed.add(canonical_json([columns, row["values_json"]]))
    require(
        all(r.get("observed") == counts[r["batch_id"]] for r in capture_rows),
        "frozen_clinical_capture_count",
    )
    require(
        set(exported) == observed and all(v == 1 for v in exported.values()), "frozen_versions_lost"
    )
    return tuple(units)


def restore_value(value: Any) -> Any:
    """只恢复已有normalize类型标签；不推断时间偏移或bit含义。"""
    if value is None or type(value) in {str, int, bool}:
        return value
    require(isinstance(value, dict), "frozen_native_type")
    kind = value.get("$type")
    if kind == "datetime":
        restored = datetime.fromisoformat(value["iso"])
    elif kind == "date":
        restored = date.fromisoformat(value["iso"])
    elif kind == "decimal":
        restored = Decimal(value["text"])
    else:
        require(False, "frozen_native_type")
    require(normalize(restored) == value, "frozen_native_roundtrip")
    return restored


class CacheFrozenSource:
    def __init__(self, frozen: FrozenRows):
        self.frozen = frozen
        self.columns = frozen.columns
        self.source_types = ("CAPTURED_SERIALIZED",) * len(self.columns)
        self.offset = 0

    def open(self) -> None:
        self.offset = 0

    def query(self, spec: Any, arguments: Any) -> CacheFrozenSource:
        require(
            spec == cache_spec("daily_course_record")
            and tuple(arguments) == (self.frozen.parameter,),
            "frozen_cache_query_scope",
        )
        validate_interface_columns(spec, self.columns)
        return self

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        require(type(size) is int and size > 0, "frozen_chunk_size")
        chunk = self.frozen.rows[self.offset : self.offset + size]
        self.offset += len(chunk)
        return [tuple(restore_value(v) for v in row) for row in chunk]

    def close(self) -> None:
        pass


class _NativeCursor:
    def __init__(self, frozen: FrozenRows):
        self.rows = frozen.rows
        self.offset = 0

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        chunk = self.rows[self.offset : self.offset + size]
        self.offset += len(chunk)
        return [tuple(restore_value(v) for v in row) for row in chunk]

    def close(self) -> None:
        pass


class ClinicalFrozenSource(ClinicalPgSource):
    """只替换open/query；fetchmany复用原clinical映射与持久审计。"""

    def __init__(self, frozen: FrozenRows, contract: Any, scope: Any, audit: Any):
        scope.validate(contract)
        require(frozen.columns == contract.columns, "frozen_clinical_columns")
        for row in frozen.rows:
            require(len(row) == len(frozen.columns), "frozen_width")
            native = dict(zip(frozen.columns, row, strict=True))
            require(
                tuple(native[k] for k in KEYS[:3]) in scope.native_cases, "frozen_clinical_case"
            )
        require(len(frozen.rows) <= scope.row_cap, "frozen_row_budget")
        self.frozen, self.contract, self.scope, self.audit = frozen, contract, scope, audit
        self.connection = self.cursor = None
        self.count = 0
        self.columns = contract.spec.source_columns
        self.source_types = ("FROZEN_PROJECTION",) * len(self.columns)

    def open(self) -> None:
        self.count = 0

    def query(self, spec: Any, arguments: Any) -> ClinicalFrozenSource:
        require(
            spec == self.contract.spec
            and tuple(arguments) == (self.scope.observation_date.isoformat(),),
            "frozen_clinical_query_scope",
        )
        self.cursor = _NativeCursor(self.frozen)
        self.audit.capture_metadata(self.contract, self.scope)
        return self
