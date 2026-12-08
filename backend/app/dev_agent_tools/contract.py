"""The finite, scoped Core catalog exposed to Studiolo MCP clients."""
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from ..dev_inbox.schemas import Label, Labels, NewTicket, Prose, Search
from ..dev_inbox.service import EVENT_SCOPES
from ..dev_workspaces.action_graph import DraftNode, Revision


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, validate_by_alias=True)


Scope = Literal["ticket:read", "ticket:create", "ticket:note", "ticket:status:write", "ticket:labels:write", "workspace:graph:read",
                "workspace:receipt:read", "workspace:draft:write"]
Positive = Annotated[int, Field(strict=True, ge=1, le=2_147_483_646)]


class IssueGrant(Input):
    agent_id: UUID
    scopes: list[Scope] = Field(min_length=1, max_length=len(get_args(Scope)))
    dev_workspace_ids: list[UUID] = Field(default_factory=list, max_length=64)
    expires_in_days: int = Field(default=30, strict=True, ge=1, le=90)

    @model_validator(mode="after")
    def explicit_targets(self):
        if any(scope.startswith("workspace:") for scope in self.scopes) != bool(self.dev_workspace_ids):
            raise ValueError("Workspace scopes require explicit development workspaces")
        return self


class ListTickets(Input):
    status: Literal["pending", "active", "resolved"] | None = "pending"
    cursor: UUID | None = None
    limit: int = Field(default=25, ge=1, le=50, strict=True)
    type: Literal["bug", "feature", "improvement", "other"] | None = None
    label: Label | None = None
    q: Search | None = None


class GetTicket(Input):
    ticket_id: UUID
    before: int | None = Field(default=None, ge=2, strict=True)
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class TicketChange(Input):
    ticket_id: UUID
    request_key: UUID
    expected_revision: Positive


class AddNote(TicketChange):
    note: Annotated[Prose, Field(min_length=1)]


class SetLabels(TicketChange):
    labels: Labels


class GraphRef(Input):
    workspace_id: UUID
    generation: Positive


class Propose(GraphRef):
    request_key: UUID
    expected_revision: Revision
    nodes: list[DraftNode] = Field(min_length=1, max_length=64)


# No dispatch, terminal, arbitrary URL/path, provider chat, graph-state setters, grant management or SQL.
TICKET_EVENTS = {
    "ticket_note": ("note", AddNote, "Add one note; does not change status."),
    "ticket_start": ("start", TicketChange, "Mark pending as active. Does not start or dispatch an agent."),
    "ticket_defer": ("defer", TicketChange, "Return an active ticket to pending."),
    "ticket_resolve": ("resolve", TicketChange, "Close a pending or active ticket as resolved."),
    "ticket_reopen": ("reopen", TicketChange, "Reopen a resolved ticket as pending."),
    "ticket_set_labels": ("set_labels", SetLabels, "Replace all labels on a ticket (up to 8); [] clears all."),
}

TOOLS = {
    "ticket_list": ("ticket:read", ListTickets, "List tickets (pending by default; null for all). Filter by type/label/status; search title/label/UUID/#number via q. Returns filtered counts and nextCursor."),
    "ticket_get": ("ticket:read", GetTicket, "Read details, permalink and one page of event history (before=nextBefore). Linked run receipts only for workspaces explicitly granted workspace:receipt:read."),
    "ticket_create": ("ticket:create", NewTicket, "Create a ticket as the current agent. Never dispatches. Reuse the UUID requestKey for the identical write after a lost response."),
    **{name: (EVENT_SCOPES[kind], schema,
              desc + " Use the current expectedRevision. Reuse requestKey only for the identical retry.")
       for name, (kind, schema, desc) in TICKET_EVENTS.items()},
    "workspace_graph": ("workspace:graph:read", GraphRef, "Read draft fields and dependencies for one allowed workspace generation."),
    "workspace_receipts": ("workspace:receipt:read", GraphRef, "Read exact attempt summaries for one allowed workspace generation, not terminal output or host paths."),
    "workspace_propose": ("workspace:draft:write", Propose, "Append new draft nodes at expectedRevision; cannot overwrite or delete existing nodes. Only human confirmation can dispatch. Reuse requestKey only for the identical retry."),
}
