from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

from ..dev_workspaces.action_graph import TicketLink
from ..utils.time import aware_utc


def no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Null characters are not supported")
    return value


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class Output(BaseModel):
    model_config = ConfigDict(from_attributes=True, alias_generator=to_camel, populate_by_name=True)


Status = Literal["pending", "active", "resolved"]
TicketType = Literal["bug", "feature", "improvement", "other"]
EventKind = Literal["note", "resolve", "reopen", "start", "defer", "set_labels"]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32), AfterValidator(no_nul)]
Labels = Annotated[list[Label], Field(max_length=8), AfterValidator(lambda labels: sorted(set(labels)))]
Search = Annotated[str, StringConstraints(strip_whitespace=True, max_length=160), AfterValidator(no_nul)]
Timestamp = Annotated[datetime, AfterValidator(aware_utc)]
Prose = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000), AfterValidator(no_nul)]


class NewTicket(Input):
    request_key: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160), AfterValidator(no_nul)]
    description: Prose = ""
    type: TicketType = "other"
    labels: Labels = Field(default_factory=list)
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(no_nul)] | None = None


class AddEvent(Input):
    request_key: UUID
    expected_revision: int = Field(strict=True, ge=1, le=2_147_483_646)
    kind: EventKind
    note: Prose | None = None
    labels: Labels | None = None

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if (self.kind == "note" and not self.note) or (self.kind != "note" and self.note is not None):
            raise ValueError("Only a note event accepts and requires note text")
        if (self.kind == "set_labels") != (self.labels is not None):
            raise ValueError("Only a set_labels event accepts and requires a label list (use [] to clear)")
        return self


class Attribution(Output):
    author_name: str
    author_kind: Literal["user", "agent"]


class TicketSummary(Attribution):
    id: UUID
    source: str
    title: str
    type: TicketType
    labels: list[str]
    number: int
    comment_count: int
    updated_at: Timestamp
    status: Status
    revision: int
    created_at: Timestamp


class TicketDetail(TicketSummary):
    description: str
    rationale: str | None
    # Human detail can include all tenant links; agent detail uses its own grant-filtered projection.
    linked_runs: list[TicketLink] = Field(default_factory=list)


class EventsOut(Attribution):
    id: UUID
    ticket_id: UUID
    kind: EventKind
    note: str | None
    previous_labels: list[str] | None = None
    labels: list[str] | None = None
    revision: int
    status: Status
    created_at: Timestamp


class TicketPage(Output):
    items: list[TicketSummary]
    next_cursor: UUID | None
    counts: dict[Status, int]


class EventPage(Output):
    items: list[EventsOut]
    next_before: int | None
