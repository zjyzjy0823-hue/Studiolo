"""User-scoped intake only: never dispatches, interprets text, or modifies a provider."""
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..dev_workspaces.service import RegistryError
from ..tenancy import current_workspace
from .models import Ticket, TicketEvent
from .schemas import AddEvent, NewTicket, Status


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


def create(db: Session, tenant: str, data: NewTicket) -> tuple[Ticket, bool]:
    keys = dict(workspace_id=_tenant(tenant), source="studiolo", source_key=str(data.request_key))
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(Ticket).values(id=str(uuid4()), title=data.title, description=data.description, **keys)
    inserted = db.execute(stmt.on_conflict_do_nothing(index_elements=list(keys)).returning(Ticket.id)).scalar_one_or_none()
    ticket = db.scalars(select(Ticket).filter_by(**keys)).one()
    if (ticket.title, ticket.description) != (data.title, data.description):
        raise RegistryError(409, "ticket_request_conflict")
    return ticket, inserted is not None


def list_tickets(db: Session, tenant: str, status: Status | None, cursor: str | None, limit: int):
    query = select(Ticket).where(Ticket.workspace_id == _tenant(tenant))
    if status:
        query = query.where(Ticket.status == status)
    if cursor:
        old = get_ticket(db, tenant, cursor)
        query = query.where(or_(Ticket.created_at < old.created_at,
                                and_(Ticket.created_at == old.created_at, Ticket.id < old.id)))
    rows = list(db.scalars(query.order_by(Ticket.created_at.desc(), Ticket.id.desc()).limit(limit + 1)))
    return rows[:limit], rows[limit - 1].id if len(rows) > limit else None


def append(db: Session, tenant: str, ticket_id: str, actor_id: int, data: AddEvent) -> tuple[TicketEvent, bool]:
    ticket = get_ticket(db, tenant, ticket_id, lock=True)
    keys = dict(workspace_id=tenant, ticket_id=ticket_id, request_key=str(data.request_key))
    old = db.scalar(select(TicketEvent).filter_by(**keys))
    if old is not None:
        if (old.kind, old.note, old.revision, old.actor_user_id) != (
            data.kind, data.note, data.expected_revision + 1, actor_id
        ):
            raise RegistryError(409, "ticket_event_request_conflict")
        return old, False
    if ticket.revision != data.expected_revision:
        raise RegistryError(409, "ticket_revision_changed")
    if (data.kind, ticket.status) in {("resolve", "resolved"), ("reopen", "pending")}:
        raise RegistryError(409, "invalid_ticket_transition")
    if data.kind != "note":
        ticket.status = "resolved" if data.kind == "resolve" else "pending"
    ticket.revision += 1
    row = TicketEvent(id=str(uuid4()), kind=data.kind, note=data.note, revision=ticket.revision,
                      status=ticket.status, actor_user_id=actor_id, **keys)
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
