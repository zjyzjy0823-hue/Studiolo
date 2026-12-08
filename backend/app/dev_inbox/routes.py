"""Only session-authenticated human Core clients can submit native work items."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..database import get_db
from ..dev_workspaces.routes import _tenant
from ..models import User
from ..runtime_mode import require_core_mode
from ..security import current_user
from . import service
from .schemas import AddEvent, EventPage, EventsOut, Label, NewTicket, Search, Status, TicketDetail, TicketPage, TicketSummary, TicketType


def enabled(response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not runtime_mode.runtime_config.dev_inbox_enabled:
        raise HTTPException(404, "dev_inbox_disabled")


router = APIRouter(prefix="/api/v1/fleet/dev/inbox", tags=["development-inbox"],
                   dependencies=[Depends(require_core_mode), Depends(enabled)])


@router.post("/tickets", response_model=TicketDetail, status_code=201, responses={200: {"model": TicketDetail}})
def create_ticket(payload: NewTicket, response: Response, db: Session = Depends(get_db), user: User = Depends(current_user)):
    with _tenant(db, user) as tenant:
        ticket, created = service.create(db, tenant, payload, actor=service.Actor.user(user.id, user.username))
        result = TicketDetail.model_validate(ticket)
        if not created:
            response.status_code = 200
        db.commit()
        return result


@router.get("/tickets", response_model=TicketPage)
def list_tickets(status: Status | None = "pending", cursor: UUID | None = None, limit: int = Query(40, ge=1, le=100),
                 type: TicketType | None = None, label: Label | None = None, q: Search | None = None,
                 db: Session = Depends(get_db), user: User = Depends(current_user)):
    with _tenant(db, user) as tenant:
        rows, after = service.list_tickets(db, tenant, status, str(cursor) if cursor else None, limit, type=type, label=label, q=q)
        return TicketPage(items=[TicketSummary.model_validate(row) for row in rows], next_cursor=after,
                          counts=service.counts(db, tenant, type=type, label=label, q=q))


@router.get("/tickets/{ticket_id}", response_model=TicketDetail)
def get_ticket(ticket_id: UUID, db: Session = Depends(get_db), user: User = Depends(current_user)):
    with _tenant(db, user) as tenant:
        return service.detail(db, tenant, str(ticket_id))


@router.get("/tickets/{ticket_id}/events", response_model=EventPage)
def list_events(ticket_id: UUID, before: int | None = Query(None, ge=2), limit: int = Query(40, ge=1, le=100),
                db: Session = Depends(get_db), user: User = Depends(current_user)):
    with _tenant(db, user) as tenant:
        rows, cursor = service.list_events(db, tenant, str(ticket_id), before, limit)
        return EventPage(items=[EventsOut.model_validate(row) for row in rows], next_before=cursor)


@router.post("/tickets/{ticket_id}/events", response_model=EventsOut, status_code=201, responses={200: {"model": EventsOut}})
def add_event(ticket_id: UUID, payload: AddEvent, response: Response,
              db: Session = Depends(get_db), user: User = Depends(current_user)):
    with _tenant(db, user) as tenant:
        row, created = service.append(db, tenant, str(ticket_id), service.Actor.user(user.id, user.username), payload)
        result = EventsOut.model_validate(row)
        if not created:
            response.status_code = 200
        db.commit()
        return result
