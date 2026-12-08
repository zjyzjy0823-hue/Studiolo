"""Passive work intake. Nothing in these tables authorizes an Agent to act."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from ..models import utcnow


class Ticket(Base):
    __tablename__ = "dev_inbox_tickets"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_dev_inbox_tenant_ticket"),
        UniqueConstraint("workspace_id", "source", "source_key", name="uq_dev_inbox_origin"),
        CheckConstraint("revision >= 1", name="ck_dev_inbox_revision"),
        CheckConstraint("status IN ('pending','resolved')", name="ck_dev_inbox_status"),
        Index("ix_dev_inbox_queue", "workspace_id", "status", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32))
    source_key: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    revision: Mapped[int] = mapped_column(default=1)


class TicketEvent(Base):
    __tablename__ = "dev_inbox_events"
    __table_args__ = (
        ForeignKeyConstraint(("workspace_id", "ticket_id"), ("dev_inbox_tickets.workspace_id", "dev_inbox_tickets.id"),
                             name="fk_dev_inbox_event_tenant_ticket", ondelete="CASCADE"),
        UniqueConstraint("workspace_id", "ticket_id", "request_key", name="uq_dev_inbox_event_request"),
        UniqueConstraint("workspace_id", "ticket_id", "revision", name="uq_dev_inbox_event_revision"),
        CheckConstraint("kind IN ('note','resolve','reopen')", name="ck_dev_inbox_event_kind"),
        CheckConstraint("status IN ('pending','resolved')", name="ck_dev_inbox_event_status"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36))
    ticket_id: Mapped[str] = mapped_column(String(36))
    request_key: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(16))
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
