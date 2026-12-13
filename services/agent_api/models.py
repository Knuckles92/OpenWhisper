"""Public v1 response contracts, deliberately separate from database rows."""

from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from meeting.state.action_items import card_data_for_agent

T = TypeVar("T")


class ClientStatus(BaseModel):
    device_id: str
    name: str
    status: Literal["online", "sharing_disabled", "unavailable"]
    meeting_intelligence: bool = False


class Page(BaseModel, Generic[T]):  # noqa: UP046 - source installs support Python 3.11
    items: list[T]
    next_cursor: str | None = None
    clients: list[ClientStatus] = Field(default_factory=list)


class ApiStatus(BaseModel):
    api_version: Literal["1"] = "1"
    read_only: Literal[True] = True
    clients: list[ClientStatus] = Field(default_factory=list)


class TranscriptionSummary(BaseModel):
    id: str
    ref: str | None = None
    number: int | None = None
    entry_kind: str | None = None
    device_id: str | None = None
    title: str | None = None
    timestamp: str
    model: str
    source_name: str | None = None
    audio_duration: float | None = None
    origin_device_id: str | None = None
    origin_device_name: str | None = None
    preview: str


class Transcription(TranscriptionSummary):
    text: str
    raw_text: str | None = None
    cleanup_provider: str | None = None
    cleanup_model: str | None = None


class Meeting(BaseModel):
    id: str
    ref: str | None = None
    number: int | None = None
    device_id: str | None = None
    title: str
    display_title: str = ""
    status: str
    started_at: str
    ended_at: str | None = None
    duration_s: float | None = None
    segment_count: int = 0
    preview: str = ""
    state_seq: int
    origin_device_id: str | None = None
    origin_device_name: str | None = None


class Segment(BaseModel):
    id: str
    device_id: str | None = None
    meeting_id: str
    start_s: float
    end_s: float
    channel: str
    text: str = Field(description="Stored segment text before reversible corrections.")
    corrected_text: str | None = Field(
        default=None, description="Text with active meeting-wide and occurrence corrections applied."
    )
    is_corrected: bool = False
    state_seq: int | None = Field(default=None, description="Meeting snapshot revision.")
    speaker_participant_id: str | None = None
    speaker_source: str


class Participant(BaseModel):
    id: str
    display_name: str
    kind: str = "others_cluster"


class InsightData(BaseModel):
    """Allowlisted card metadata; future internal fields stay private."""

    heading: str | None = None
    start_s: float | None = None
    owner_participant_id: str | None = None
    due_date: str | None = Field(default=None, description="Action deadline as recorded, including relative dates.")
    severity: str | None = None


class Insight(BaseModel):
    id: str
    card: str
    text: str = ""
    status: str = "proposed"
    pinned: bool = False
    data: InsightData = Field(default_factory=InsightData)
    evidence: list[str] = Field(default_factory=list)

    @field_validator("data", mode="before")
    @classmethod
    def normalize_action_data(cls, value: object, info: ValidationInfo) -> object:
        if isinstance(value, dict):
            return card_data_for_agent(info.data.get("card", ""), value)
        return value


class Question(BaseModel):
    id: str
    text: str = ""
    status: str = "open"
    answer: str | None = None
    answer_source: str | None = None
    evidence: list[str] = Field(default_factory=list)


class Report(BaseModel):
    id: str
    title: str = ""
    request: str = ""
    status: str = "running"
    markdown: str = ""


class MeetingInsights(BaseModel):
    meeting_id: str
    ref: str | None = None
    device_id: str | None = None
    state_seq: int
    snapshot_available: bool
    rolling_summary: str = ""
    rolling_summary_evidence: list[str] = Field(default_factory=list)
    participants: list[Participant] = Field(default_factory=list)
    cards: list[Insight] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    custom_reports: list[Report] = Field(default_factory=list)


class SearchHit(BaseModel):
    kind: Literal["transcription", "meeting", "segment"]
    id: str
    ref: str | None = None
    device_id: str | None = None
    origin_device_name: str | None = None
    meeting_id: str | None = None
    title: str
    timestamp: str
    excerpt: str
    matched_field: Literal["text", "corrected_text", "raw_text", "source_name", "title", "ref"]
    is_corrected: bool | None = None
    state_seq: int | None = None
    start_s: float | None = None
    end_s: float | None = None
    origin_device_id: str | None = None
    resource: str


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail
