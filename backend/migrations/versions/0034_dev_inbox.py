"""Store private native tickets and ordered, idempotent intake receipts."""
from alembic import op
import sqlalchemy as sa

revision = "0034_dev_inbox"
down_revision = "0032_workspace_control_lease"
branch_labels = None
depends_on = None


def upgrade():
    tickets, events = "dev_inbox_tickets", "dev_inbox_events"
    op.create_table(
        tickets,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_key", sa.String(128), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.UniqueConstraint("workspace_id", "id", name="uq_dev_inbox_tenant_ticket"),
        sa.UniqueConstraint("workspace_id", "source", "source_key", name="uq_dev_inbox_origin"),
        sa.CheckConstraint("revision >= 1", name="ck_dev_inbox_revision"),
        sa.CheckConstraint("status IN ('pending','resolved')", name="ck_dev_inbox_status"),
    )
    op.create_index("ix_dev_inbox_queue", tickets, ["workspace_id", "status", "created_at", "id"])
    op.create_table(
        events,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("ticket_id", sa.String(36), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(("workspace_id", "ticket_id"), (tickets + ".workspace_id", tickets + ".id"),
                                name="fk_dev_inbox_event_tenant_ticket", ondelete="CASCADE"),
        sa.UniqueConstraint("workspace_id", "ticket_id", "request_key", name="uq_dev_inbox_event_request"),
        sa.UniqueConstraint("workspace_id", "ticket_id", "revision", name="uq_dev_inbox_event_revision"),
        sa.CheckConstraint("kind IN ('note','resolve','reopen')", name="ck_dev_inbox_event_kind"),
        sa.CheckConstraint("status IN ('pending','resolved')", name="ck_dev_inbox_event_status"),
    )
    if op.get_bind().dialect.name == "postgresql":
        for table in (tickets, events):
            clause = "workspace_id = current_setting('app.workspace_id', true)"
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY workspace_scope ON {table} USING ({clause}) WITH CHECK ({clause})")


def downgrade():
    op.drop_table("dev_inbox_events")
    op.drop_table("dev_inbox_tickets")
