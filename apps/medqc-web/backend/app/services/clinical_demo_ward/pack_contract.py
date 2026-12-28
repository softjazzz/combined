"""临床演示病区数据包合同校验（clinical_demo_pack_v1，业务端与同步端共用）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

CONTRACT_VERSION = "clinical_demo_pack_v1"
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_SAFE_INSTITUTE_PREFIXES = {
    "standard": "DEMO_STD_",
    "historical": "DEMO_HIST_",
}


def parse_demo_clock(value: str | datetime) -> datetime:
    """解析演示业务时钟并归一化为东八区 naive datetime（精确到秒）。"""
    if isinstance(value, datetime):
        dt = (
            value.replace(tzinfo=None)
            if value.tzinfo is None
            else value.astimezone(_SHANGHAI_TZ).replace(tzinfo=None)
        )
        return dt.replace(microsecond=0)
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("demo_clock_required")
    normalized = raw.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    if len(normalized) == 10:
        normalized = normalized + "T09:30:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("invalid_demo_clock_format") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_SHANGHAI_TZ).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


class DemoTimelineMilestone(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demo_clock: str = Field(..., min_length=10, max_length=32)
    day_label: str = Field(..., min_length=1, max_length=64)
    summary: str = Field(..., min_length=1, max_length=240)

    @field_validator("demo_clock")
    @classmethod
    def _validate_clock(cls, v: str) -> str:
        return parse_demo_clock(v).isoformat(timespec="seconds")


class DemoCaseDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    institute_id: str = Field(..., min_length=3, max_length=64)
    patient_id: str = Field(..., min_length=2, max_length=64)
    visit_id: str = Field(..., min_length=2, max_length=64)
    bed_no: str = Field(default="", max_length=32)
    department: str = Field(default="", max_length=64)
    scenario_tag: str = Field(default="", max_length=64)
    anchor_admission_time: str = Field(..., min_length=10, max_length=32)
    anchor_discharge_time: str | None = Field(default=None, max_length=32)

    @field_validator("institute_id", "patient_id", "visit_id")
    @classmethod
    def _validate_ids(cls, v: str) -> str:
        clean = v.strip()
        if not _ID_RE.fullmatch(clean):
            raise ValueError("invalid_demo_case_identifier")
        return clean

    @field_validator("anchor_admission_time")
    @classmethod
    def _validate_adm(cls, v: str) -> str:
        return parse_demo_clock(v).isoformat(timespec="seconds")

    @field_validator("anchor_discharge_time")
    @classmethod
    def _validate_dis(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        return parse_demo_clock(v).isoformat(timespec="seconds")


class DemoWardDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ward_id: str = Field(..., min_length=2, max_length=48)
    ward_name: str = Field(..., min_length=2, max_length=80)
    department: str = Field(..., min_length=1, max_length=64)
    description: str = Field(default="", max_length=240)
    default_demo_clock: str = Field(..., min_length=10, max_length=32)
    min_demo_clock: str = Field(..., min_length=10, max_length=32)
    max_demo_clock: str = Field(..., min_length=10, max_length=32)
    timeline_milestones: list[DemoTimelineMilestone] = Field(default_factory=list, max_length=30)
    cases: list[DemoCaseDescriptor] = Field(..., min_length=1, max_length=50)

    @field_validator("ward_id")
    @classmethod
    def _validate_ward_id(cls, v: str) -> str:
        clean = v.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,47}", clean):
            raise ValueError("invalid_demo_ward_id")
        return clean

    @field_validator("default_demo_clock", "min_demo_clock", "max_demo_clock")
    @classmethod
    def _validate_clocks(cls, v: str) -> str:
        return parse_demo_clock(v).isoformat(timespec="seconds")


class DemoPackManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 必须由数据包清单显式声明，严禁通过默认值放行缺失字段
    contract_version: Literal["clinical_demo_pack_v1"] = Field(...)
    pack_id: str = Field(..., min_length=2, max_length=64)
    pack_name: str = Field(..., min_length=2, max_length=120)
    source_mode: Literal["standard", "historical"]
    deidentified: StrictBool = Field(...)
    generated_at: str = Field(default="", max_length=40)
    wards: list[DemoWardDefinition] = Field(..., min_length=1, max_length=20)

    def fingerprint(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def validate_demo_pack_manifest(
    raw: Mapping[str, Any],
    *,
    expected_mode: Literal["standard", "historical"] | None = None,
) -> DemoPackManifest:
    """严格校验演示数据包清单：核对合同版本、脱敏声明、机构前缀隔离、时钟边界与三键唯一性。"""
    manifest = DemoPackManifest.model_validate(raw)
    if expected_mode is not None and manifest.source_mode != expected_mode:
        raise ValueError(f"demo_pack_mode_mismatch:{manifest.source_mode}!={expected_mode}")
    if not manifest.deidentified:
        raise ValueError("demo_pack_must_be_deidentified")

    required_prefix = _SAFE_INSTITUTE_PREFIXES[manifest.source_mode]
    seen_wards: set[str] = set()
    for ward in manifest.wards:
        if ward.ward_id in seen_wards:
            raise ValueError(f"duplicate_demo_ward_id:{ward.ward_id}")
        seen_wards.add(ward.ward_id)
        min_dt = parse_demo_clock(ward.min_demo_clock)
        max_dt = parse_demo_clock(ward.max_demo_clock)
        def_dt = parse_demo_clock(ward.default_demo_clock)
        if not (min_dt <= def_dt <= max_dt):
            raise ValueError(f"invalid_demo_clock_bounds:{ward.ward_id}")
        seen_tri: set[tuple[str, str, str]] = set()
        for case in ward.cases:
            if not case.institute_id.startswith(required_prefix):
                raise ValueError(
                    f"demo_case_institute_prefix_invalid:{case.institute_id} expected={required_prefix}*"
                )
            tri = (case.institute_id, case.patient_id, case.visit_id)
            if tri in seen_tri:
                raise ValueError(f"duplicate_demo_case_tri_key:{tri}")
            seen_tri.add(tri)
    return manifest
