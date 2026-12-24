"""MDT 准备接口白名单。禁止直接返回快照、三键、病历正文或回放意见。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)

Mode = Literal["live", "replay", "post_discharge"]
AnchorType = Literal["consultation", "presurg_discussion", "diffcase_discussion", "manual"]
Availability = Literal["available", "missing", "empty"]
CoverageStatus = Literal[
    "available",
    "empty_confirmed",
    "pending_report",
    "unknown_coverage",
    "not_integrated",
    "query_failed",
    "unauthorized",
]


class SourceCoverageItem(BaseModel):
    source_key: str
    label: str
    status: CoverageStatus
    status_label: str
    count: int = 0
    latest_time: datetime | None = None
    basis: str = ""


class Anchor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    anchor_type: AnchorType
    anchor_record_id: str | None = Field(default=None, min_length=1, max_length=256)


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
    legacy_source_content_hash: str = Field(default="", exclude=True)
    availability: dict[str, Availability]
    source_coverage: list[SourceCoverageItem] = Field(default_factory=list)
    lab_trends: dict | None = None
    estimated_counts: PlanCounts
    consultation_requests: list[ConsultationRequest] = Field(default_factory=list)
    prefill_reason: str
    default_departments: list[str]
    clues: list[Clue]
    gaps: Gaps
    warnings: list[str]
    generation_enabled: bool = False
    source_token: str | None = None
    nominations: dict[str, list[dict[str, str]]] = Field(default_factory=dict)


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Department = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class DiscussionPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Question
    origin: Literal["doctor", "ai", "consultation"]
    ai_original: Question | None = None

    @model_validator(mode="after")
    def provenance(self):
        if (self.origin == "ai") != bool(self.ai_original):
            raise ValueError("请保留采纳的原始建议")
        return self


class SuggestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Identifier
    patient_id: Identifier
    visit_id: Identifier
    mode: Mode
    cutoff_time: str = Field(max_length=40)
    anchor: Anchor | None = None
    source_content_hash: str = Field(min_length=1, max_length=128)
    source_token: str = Field(min_length=1, max_length=128)
    discussion_points: list[DiscussionPoint] = Field(default_factory=list, max_length=5)
    departments: list[Department] = Field(default_factory=list, max_length=20)
    length: Literal["standard", "brief"] = "standard"
    scene: Literal["internal", "external", "remote"] = "internal"
    confirmed: StrictBool = False

    @model_validator(mode="after")
    def check_scope(self):
        if (self.mode == "replay") != bool(self.anchor):
            raise ValueError("回放必须指定锚点")
        if self.anchor and (self.anchor.anchor_type == "manual") == bool(self.anchor.anchor_record_id):
            raise ValueError("锚点编号与类型不匹配")
        return self


class GenerateRequest(SuggestionRequest):
    discussion_points: list[DiscussionPoint] = Field(min_length=1, max_length=5)
    confirmed: StrictBool
    expected_material_id: Identifier | None = None
    expected_revision: StrictInt | None = Field(default=None, ge=1, le=2147483647)

    @model_validator(mode="after")
    def check_confirmation(self):
        if not self.confirmed:
            raise ValueError("请核对并确认讨论点")
        if (self.expected_material_id is None) != (self.expected_revision is None):
            raise ValueError("并发版本基准须同时提供材料编号与修订号")
        return self


class ReviewRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: StrictInt = Field(ge=1, le=2147483647)


class BlockAction(ReviewRevision):
    action: Literal["edit", "delete", "confirm"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=0, max_length=4000)] | None = (
        None
    )
    issue: (
        Literal[
            "number_unverified",
            "citation_unverified",
            "wording_unverified",
            "directive_unverified",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "edit") != (self.text is not None) or (self.action == "confirm") != (
            self.issue is not None
        ):
            raise ValueError("请提交与当前操作一致的内容")
        return self


class AlertAcknowledgement(ReviewRevision):
    alert_id: Identifier


class SectionConfirm(ReviewRevision):
    section: str = Field(min_length=1, max_length=80)
    block_ids: list[Identifier] = Field(min_length=1, max_length=200)
