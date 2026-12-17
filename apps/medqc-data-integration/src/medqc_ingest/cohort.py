"""冻结的实际出院病例名单；不读取首页、不根据文书是否存在决定病例范围。"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from medqc_ingest.config import source_zone
from medqc_ingest.domain import ErrorKind, IngestError, canonical_json, denormalize

KEY_FIELDS = ("institute_id", "patient_id", "visit_id")


def require(value: bool, code: str) -> None:
    if not value:
        raise IngestError(ErrorKind.CONFIGURATION, code)


def case_key(payload: Mapping) -> tuple[str, str, str]:
    values = []
    for field in KEY_FIELDS:
        value = denormalize(payload.get(field))
        # 三键不转浮点、不去前导零，不把布尔或有空白的标识猜成其它病例。
        if type(value) is int:
            value = str(value)
        require(
            isinstance(value, str) and bool(value) and value.strip() == value and len(value) <= 256,
            "cohort_case_key_invalid",
        )
        values.append(value)
    return tuple(values)


def actual_time(value: object) -> datetime:
    value = denormalize(value)
    if isinstance(value, str):
        require(
            bool(
                re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?",
                    value,
                )
            ),
            "cohort_actual_discharge_clock_required",
        )
        try:
            value = re.sub(
                r"\.(\d{1,6})(?=Z|[+-]\d{2}:?\d{2}$|$)", lambda m: "." + m[1].ljust(6, "0"), value
            )
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise IngestError(ErrorKind.CONFIGURATION, "cohort_invalid_discharge_time") from None
    require(isinstance(value, datetime) and value.year >= 1900, "cohort_invalid_discharge_time")
    zone = source_zone("Asia/Shanghai")
    return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)


@dataclass(frozen=True)
class DischargeCohort:
    cohort_id: str
    sha256: str
    members: frozenset[tuple[str, str, str]]
    acquisition_start: str
    acquisition_end: str
    month: str

    def matches(self, payload: Mapping) -> bool:
        return case_key(payload) in self.members

    def check_window(self, start: str, end: str) -> None:
        require(
            self.acquisition_start <= start <= end <= self.acquisition_end,
            "cohort_acquisition_window_outside_approval",
        )


def parse_cohort(document: dict, checksum: str) -> DischargeCohort:
    require(
        isinstance(document, dict)
        and set(document)
        == {"version", "cohort_id", "month", "timezone", "source", "acquisition", "members"},
        "cohort_document_fields",
    )
    require(
        document["version"] == "actual-discharge-cohort-v1"
        and document["timezone"] == "Asia/Shanghai",
        "cohort_version_or_zone",
    )
    identifier = str(UUID(document["cohort_id"]))
    require(identifier == document["cohort_id"], "cohort_identifier")
    source = document["source"]
    require(
        isinstance(source, dict)
        and set(source) == {"kind", "identifier", "hospital_confirmed", "confirmation_reference"},
        "cohort_source_fields",
    )
    require(
        source["kind"] == "his_discharge_register" and source["hospital_confirmed"] is True,
        "cohort_source_not_confirmed",
    )
    name = source["identifier"]
    require(
        isinstance(name, str)
        and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}", name))
        and name.casefold() not in {"mr", "web.mr", "cdm.mr", "homepage"},
        "cohort_mr_not_a_roster",
    )
    require(
        isinstance(source["confirmation_reference"], str)
        and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", source["confirmation_reference"])),
        "cohort_confirmation_reference",
    )
    month = document["month"]
    require(isinstance(month, str) and bool(re.fullmatch(r"\d{4}-\d{2}", month)), "cohort_month")
    try:
        begin = datetime.fromisoformat(month + "-01T00:00:00").replace(
            tzinfo=source_zone("Asia/Shanghai")
        )
        finish = (begin.replace(day=28) + timedelta(days=4)).replace(day=1)
        start, end = document["acquisition"]["start"], document["acquisition"]["end"]
        require(set(document["acquisition"]) == {"start", "end"}, "cohort_acquisition_fields")
        for day in (start, end):
            require(
                isinstance(day, str) and datetime.fromisoformat(day).date().isoformat() == day,
                "cohort_acquisition_date",
            )
        require(
            "1900-01-01" <= start <= end and end >= (finish - timedelta(days=1)).date().isoformat(),
            "cohort_acquisition_range",
        )
    except (ValueError, TypeError, KeyError):
        raise IngestError(ErrorKind.CONFIGURATION, "cohort_dates_invalid") from None
    require(
        isinstance(document["members"], list) and 0 < len(document["members"]) <= 100000,
        "cohort_member_count",
    )
    keys = set()
    for member in document["members"]:
        require(
            isinstance(member, dict)
            and set(member) == {*KEY_FIELDS, "actual_discharge_at", "admission_at"},
            "cohort_member_fields",
        )
        require(
            all(isinstance(member.get(k), str) for k in KEY_FIELDS),
            "cohort_manifest_keys_must_be_strings",
        )
        key = case_key(member)
        require(key not in keys, "cohort_duplicate_case")
        discharge = actual_time(member["actual_discharge_at"])
        require(begin <= discharge < finish, "cohort_discharge_outside_month")
        # 为住院期间采集留显式边界，入院时间不明则不能伪称全住院期完整。
        admission = member["admission_at"]
        if admission is not None:
            admitted = actual_time(admission)
            require(
                admitted <= discharge and start <= admitted.date().isoformat(),
                "cohort_admission_or_acquisition_gap",
            )
        keys.add(key)
    return DischargeCohort(identifier, checksum, frozenset(keys), start, end, month)


def load_cohort(directory: Path, identifier: str, checksum: str) -> DischargeCohort:
    require(
        str(UUID(identifier)) == identifier and bool(re.fullmatch(r"[a-f0-9]{64}", checksum)),
        "cohort_reference_invalid",
    )
    require(
        directory.is_absolute() and directory.is_dir() and not directory.is_symlink(),
        "cohort_directory_invalid",
    )
    path = directory / (identifier + ".json")
    require(
        path.is_file() and not path.is_symlink() and path.stat().st_size <= 32 * 1024 * 1024,
        "cohort_file_invalid",
    )
    if sys.platform == "linux":
        for protected in (directory, path):
            metadata = protected.stat()
            require(
                metadata.st_uid == 0 and not stat.S_IMODE(metadata.st_mode) & 0o027,
                "cohort_file_permissions",
            )
    body = path.read_bytes()
    require(hashlib.sha256(body).hexdigest() == checksum, "cohort_file_hash_mismatch")
    try:
        document = json.loads(body)
        result = parse_cohort(document, checksum)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise IngestError(ErrorKind.CONFIGURATION, "cohort_file_format") from None
    require(result.cohort_id == identifier, "cohort_file_identity")
    return result


def canonical_cohort(document: dict) -> bytes:
    body = (canonical_json(document) + "\n").encode("utf-8")
    parse_cohort(document, hashlib.sha256(body).hexdigest())
    return body
