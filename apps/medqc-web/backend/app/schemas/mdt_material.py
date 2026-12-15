"""MDT 准备接口白名单。禁止直接返回快照、三键、病历正文或回放意见。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Mode = Literal["live", "replay", "post_discharge"]
AnchorType = Literal["consultation", "presurg_discussion", "diffcase_discussion", "manual"]
Availability = Literal["available", "missing", "empty"]


class Anchor(BaseModel):
    anchor_type: AnchorType
    anchor_record_id: str | None


class AnchorCandidate(Anchor):
    anchor_record_id: str
    record_time: datetime
    department: str
    is_mdt: bool


class SelectedScope(BaseModel):
    mode: Mode
    cutoff_time: datetime
    anchor: Anchor | None


class PlanCounts(BaseModel):
    intensive_docs: int
    light_docs: int
    lab_items: int
    lab_rows: int
    exam_reports: int
    gaps: int


class Clue(BaseModel):
    source: str
    text: str
    available_at: datetime | None = None


class Gaps(BaseModel):
    qc: list[str] = Field(default_factory=list)
    department_checklist: list[str] = Field(default_factory=list)


class ConsultationRequest(BaseModel):
    record_id: str
    request_time: datetime
    purpose: str


class PreparedCase(BaseModel):
    admission_time: datetime
    discharge_time: datetime | None
    department: str
    default_mode: Mode
    default_anchor_record_id: str | None
    anchors: list[AnchorCandidate]
    selected: SelectedScope
    source_content_hash: str
    availability: dict[str, Availability]
    estimated_counts: PlanCounts
    consultation_requests: list[ConsultationRequest] = Field(default_factory=list)
    prefill_reason: str
    default_departments: list[str]
    clues: list[Clue]
    gaps: Gaps
    warnings: list[str]
