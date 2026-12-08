from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

from ..utils.time import aware_utc


def no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Null characters are not supported")
    return value


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class Output(BaseModel):
    model_config = ConfigDict(from_attributes=True, alias_generator=to_camel, populate_by_name=True)


Status = Literal["pending", "resolved"]
Timestamp = Annotated[datetime, AfterValidator(aware_utc)]
Prose = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000), AfterValidator(no_nul)]


class NewTicket(Input):
    request_key: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160), AfterValidator(no_nul)]
    description: Prose = ""


class AddEvent(Input):
    request_key: UUID
    expected_revision: int = Field(strict=True, ge=1, le=2_147_483_646)
    kind: Literal["note", "resolve", "reopen"]
    note: Prose | None = None

    @model_validator(mode="after")
    def validate_note(self) -> Self:
        if (self.kind == "note" and not self.note) or (self.kind != "note" and self.note is not None):
            raise ValueError("Only a note event accepts and requires note text")
        return self


class TicketSummary(Output):
    id: UUID
    source: str
    title: str
    status: Status
    revision: int
    created_at: Timestamp


class TicketDetail(TicketSummary):
    description: str


class EventsOut(Output):
    id: UUID
    ticket_id: UUID
    kind: Literal["note", "resolve", "reopen"]
    note: str | None
    revision: int
    status: Status
    created_at: Timestamp


class TicketPage(Output):
    items: list[TicketSummary]
    next_cursor: UUID | None


class EventPage(Output):
    items: list[EventsOut]
    next_before: int | None
