"""User-scoped intake only: never dispatches, interprets text, or modifies a provider."""
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..dev_workspaces.service import RegistryError
from ..models import User, Workspace, utcnow
from ..tenancy import current_workspace
from .models import Ticket, TicketCounter, TicketEvent, TicketLabel
from .schemas import AddEvent, NewTicket, Status, TicketDetail, TicketType


def _tenant(workspace_id: str) -> str:
    if not workspace_id or current_workspace.get() != workspace_id:
        raise RegistryError(404, "ticket_not_found")
    return workspace_id


def get_ticket(db: Session, tenant: str, ticket_id: str, *, lock: bool = False) -> Ticket:
    conditions = (Ticket.workspace_id == _tenant(tenant), Ticket.id == ticket_id)
    query = select(Ticket).where(*conditions).execution_options(populate_existing=True)
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(update(Ticket).where(*conditions).values(revision=Ticket.revision)
                       .execution_options(synchronize_session=False))
        else:
            query = query.with_for_update()
    ticket = db.scalar(query)
    if ticket is None:
        raise RegistryError(404, "ticket_not_found")
    return ticket


@dataclass(frozen=True)
class Actor:
    kind: Literal["user", "agent"]
    id: str
    name: str
    scopes: frozenset[str] = frozenset()

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"

    @classmethod
    def agent(cls, id: str, name: str, *, scopes: Iterable[str] = ()):
        return cls("agent", str(id), name, frozenset(scopes))

    @classmethod
    def user(cls, id: int, name: str):
        return cls("user", str(id), name)

    def require_ticket_scope(self, scope: str):
        if self.kind == "agent" and scope not in self.scopes:
            raise RegistryError(403, "scope_denied")


def _owner(db: Session, tenant: str) -> Actor:
    user = db.scalars(select(User).join(Workspace, Workspace.owner_user_id == User.id).where(Workspace.id == tenant)).one()
    return Actor.user(user.id, user.username)


def create(db: Session, tenant: str, data: NewTicket, *, actor: Actor | None = None) -> tuple[Ticket, bool]:
    tenant = _tenant(tenant)
    actor = actor or _owner(db, tenant)
    actor.require_ticket_scope("ticket:create")
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    # Serialize all new numbers (and same-key races) before checking the receipt. The insert
    # obtains sqlite's database write lock; PG additionally locks the existing counter row.
    db.execute(insert(TicketCounter).values(workspace_id=tenant, last_number=0)
               .on_conflict_do_nothing(index_elements=["workspace_id"]))
    counter = db.scalars(select(TicketCounter).where(TicketCounter.workspace_id == tenant)
                         .with_for_update().execution_options(populate_existing=True)).one()
    keys = dict(workspace_id=tenant, actor_key=actor.key, source_key=str(data.request_key))
    ticket = db.scalar(select(Ticket).filter_by(**keys))
    if ticket is not None:
        # Labels are now editable. A retried create compares against the labels at creation, not today's.
        initial = db.scalar(select(TicketEvent.previous_labels).where(TicketEvent.workspace_id == tenant,
            TicketEvent.ticket_id == ticket.id, TicketEvent.kind == "set_labels").order_by(TicketEvent.revision).limit(1))
        create_labels = ticket.labels if initial is None else initial
        if (ticket.title, ticket.description, ticket.type, create_labels, ticket.rationale) != (
            data.title, data.description, data.type, data.labels, data.rationale
        ):
            raise RegistryError(409, "ticket_request_conflict")
        return ticket, False
    counter.last_number += 1
    ticket = Ticket(id=str(uuid4()), source="studiolo" if actor.kind == "user" else "agent",
                    author_name=actor.name, number=counter.last_number, title=data.title, description=data.description,
                    type=data.type, rationale=data.rationale, **keys)
    ticket.label_rows = [TicketLabel(label=label) for label in data.labels]
    db.add(ticket)
    db.flush()
    return ticket, True


def detail(db: Session, tenant: str, ticket_id: str) -> TicketDetail:
    from ..dev_workspaces.action_graph import ticket_links
    result = TicketDetail.model_validate(get_ticket(db, tenant, ticket_id))
    result.linked_runs = ticket_links(db, tenant, ticket_id)
    return result


def _filters(tenant: str, type: TicketType | None, label: str | None, q: str | None):
    filters = [Ticket.workspace_id == _tenant(tenant)]
    if type:
        filters.append(Ticket.type == type)
    if label:
        filters.append(Ticket.label_rows.any(TicketLabel.label == label))
    if q and q.strip():
        term = q.strip()
        # Keep label matches scoped to the exact ticket, not to another tenant's labels.
        conditions = [Ticket.title.icontains(term, autoescape=True), Ticket.id.icontains(term, autoescape=True),
                      Ticket.label_rows.any(TicketLabel.label.icontains(term, autoescape=True))]
        possible_number = term.removeprefix("#")
        if possible_number.isascii() and possible_number.isdigit() and len(possible_number) <= 9:
            conditions.append(Ticket.number == int(possible_number))
        filters.append(or_(*conditions))
    return filters


def counts(db: Session, tenant: str, *, type: TicketType | None = None, label: str | None = None,
           q: str | None = None) -> dict[str, int]:
    result = dict(pending=0, active=0, resolved=0)
    result.update(dict(db.execute(select(Ticket.status, func.count()).where(*_filters(tenant, type, label, q))
                                  .group_by(Ticket.status)).all()))
    return result


def list_tickets(db: Session, tenant: str, status: Status | None, cursor: str | None, limit: int, *,
                 type: TicketType | None = None, label: str | None = None, q: str | None = None):
    query = select(Ticket).where(*_filters(tenant, type, label, q))
    if status:
        query = query.where(Ticket.status == status)
    if cursor:
        old = get_ticket(db, tenant, cursor)
        query = query.where(or_(Ticket.created_at < old.created_at,
                                and_(Ticket.created_at == old.created_at, Ticket.id < old.id)))
    rows = list(db.scalars(query.order_by(Ticket.created_at.desc(), Ticket.id.desc()).limit(limit + 1)))
    return rows[:limit], rows[limit - 1].id if len(rows) > limit else None


_TRANSITIONS = {("pending", "start"): "active", ("active", "defer"): "pending",
                ("pending", "resolve"): "resolved", ("active", "resolve"): "resolved",
                ("resolved", "reopen"): "pending"}

EVENT_SCOPES = {"note": "ticket:note", "start": "ticket:status:write", "defer": "ticket:status:write",
                "resolve": "ticket:status:write", "reopen": "ticket:status:write", "set_labels": "ticket:labels:write"}


def append(db: Session, tenant: str, ticket_id: str, actor: Actor | int, data: AddEvent) -> tuple[TicketEvent, bool]:
    if isinstance(actor, int):
        actor = Actor.user(actor, db.scalars(select(User.username).where(User.id == actor)).one())
    actor.require_ticket_scope(EVENT_SCOPES[data.kind])
    ticket = get_ticket(db, tenant, ticket_id, lock=True)
    keys = dict(workspace_id=tenant, ticket_id=ticket_id, actor_key=actor.key, request_key=str(data.request_key))
    old = db.scalar(select(TicketEvent).filter_by(**keys))
    if old is not None:
        if (old.kind, old.note, old.labels, old.revision) != (data.kind, data.note, data.labels, data.expected_revision + 1):
            raise RegistryError(409, "ticket_event_request_conflict")
        return old, False
    if ticket.revision != data.expected_revision:
        raise RegistryError(409, "ticket_revision_changed")
    previous_labels = None
    if data.kind == "set_labels":
        previous_labels = ticket.labels
        if previous_labels == data.labels:
            raise RegistryError(409, "ticket_labels_unchanged")
        current = {row.label: row for row in ticket.label_rows}
        ticket.label_rows = [current.get(label) or TicketLabel(label=label) for label in data.labels]
    elif data.kind == "note":
        ticket.comment_count += 1
    else:
        status = _TRANSITIONS.get((ticket.status, data.kind))
        if status is None:
            raise RegistryError(409, "invalid_ticket_transition")
        ticket.status = status
    ticket.revision += 1
    ticket.updated_at = utcnow()
    row = TicketEvent(id=str(uuid4()), kind=data.kind, note=data.note, previous_labels=previous_labels,
                      labels=data.labels, revision=ticket.revision,
                      status=ticket.status, author_name=actor.name, created_at=ticket.updated_at,
                      actor_user_id=int(actor.id) if actor.kind == "user" else None, **keys)
    db.add(row)
    db.flush()
    return row, True


def list_events(db: Session, tenant: str, ticket_id: str, before: int | None, limit: int):
    get_ticket(db, tenant, ticket_id)
    query = select(TicketEvent).where(TicketEvent.workspace_id == tenant, TicketEvent.ticket_id == ticket_id)
    if before is not None:
        query = query.where(TicketEvent.revision < before)
    rows = list(db.scalars(query.order_by(TicketEvent.revision.desc()).limit(limit + 1)))
    return rows[:limit], rows[limit - 1].revision if len(rows) > limit else None
