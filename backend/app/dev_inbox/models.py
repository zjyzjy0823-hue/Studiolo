"""Passive work intake. Nothing in these tables authorizes an Agent to act."""
from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base
from ..models import utcnow


class TicketCounter(Base):
    """Tenant-local serialization point for human-readable numbers."""
    __tablename__ = "dev_inbox_counters"
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    last_number: Mapped[int] = mapped_column(default=0)


class Ticket(Base):
    __tablename__ = "dev_inbox_tickets"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_dev_inbox_tenant_ticket"),
        UniqueConstraint("workspace_id", "actor_key", "source_key", name="uq_dev_inbox_actor_origin"),
        UniqueConstraint("workspace_id", "number", name="uq_dev_inbox_number"),
        CheckConstraint("type IN ('bug','feature','improvement','other')", name="ck_dev_inbox_type"),
        CheckConstraint("revision >= 1", name="ck_dev_inbox_revision"),
        CheckConstraint("status IN ('pending','active','resolved')", name="ck_dev_inbox_status"),
        Index("ix_dev_inbox_queue", "workspace_id", "status", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32))
    source_key: Mapped[str] = mapped_column(String(128))
    actor_key: Mapped[str] = mapped_column(String(80))
    author_name: Mapped[str] = mapped_column(String(120))
    number: Mapped[int] = mapped_column()
    type: Mapped[str] = mapped_column(String(16), default="other", server_default="other")
    rationale: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    comment_count: Mapped[int] = mapped_column(default=0, server_default="0")
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    revision: Mapped[int] = mapped_column(default=1)
    label_rows: Mapped[list["TicketLabel"]] = relationship(lazy="selectin", order_by="TicketLabel.label",
                                                            cascade="all, delete-orphan")

    @property
    def author_kind(self) -> str:
        return self.actor_key.partition(":")[0]

    @property
    def labels(self) -> list[str]:
        # Match Labels' canonical order even when the database uses a different text collation.
        return sorted(row.label for row in self.label_rows)


class TicketLabel(Base):
    __tablename__ = "dev_inbox_labels"
    __table_args__ = (
        ForeignKeyConstraint(("workspace_id", "ticket_id"), ("dev_inbox_tickets.workspace_id", "dev_inbox_tickets.id"),
                             name="fk_dev_inbox_label_tenant_ticket", ondelete="CASCADE"),
        Index("ix_dev_inbox_label_search", "workspace_id", "label", "ticket_id"),
    )
    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    label: Mapped[str] = mapped_column(String(32), primary_key=True)


class TicketEvent(Base):
    __tablename__ = "dev_inbox_events"
    __table_args__ = (
        ForeignKeyConstraint(("workspace_id", "ticket_id"), ("dev_inbox_tickets.workspace_id", "dev_inbox_tickets.id"),
                             name="fk_dev_inbox_event_tenant_ticket", ondelete="CASCADE"),
        UniqueConstraint("workspace_id", "ticket_id", "actor_key", "request_key", name="uq_dev_inbox_actor_event_request"),
        UniqueConstraint("workspace_id", "ticket_id", "revision", name="uq_dev_inbox_event_revision"),
        CheckConstraint("kind IN ('note','resolve','reopen','start','defer','set_labels')", name="ck_dev_inbox_event_kind"),
        CheckConstraint("(kind = 'set_labels' AND previous_labels IS NOT NULL AND labels IS NOT NULL) OR "
                        "(kind != 'set_labels' AND previous_labels IS NULL AND labels IS NULL)",
                        name="ck_dev_inbox_event_labels"),
        CheckConstraint("status IN ('pending','active','resolved')", name="ck_dev_inbox_event_status"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36))
    ticket_id: Mapped[str] = mapped_column(String(36))
    request_key: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    # Immutable before/after labels let a historical event and the original create request replay exactly.
    previous_labels: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    labels: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    revision: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(16))
    actor_key: Mapped[str] = mapped_column(String(80))
    author_name: Mapped[str] = mapped_column(String(120))
    # Agent authors have a distinct persistent identity; never impersonate the owner.
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def author_kind(self) -> str:
        return self.actor_key.partition(":")[0]
