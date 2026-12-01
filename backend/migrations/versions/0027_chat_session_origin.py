"""Add orchestration provenance to Core chat sessions."""

from alembic import op
import sqlalchemy as sa


revision = "0027_chat_session_origin"
down_revision = "0026_orch_foundation"
branch_labels = None
depends_on = None


def upgrade():
    # An inline check lets SQLite add and drop the column without rebuilding the parent table.
    op.add_column("chat_sessions", sa.Column(
        "kind", sa.String(20),
        sa.CheckConstraint("kind IN ('chat', 'orch')", name="ck_chat_sessions_kind"),
        nullable=False, server_default="chat",
    ))
    op.add_column("chat_sessions", sa.Column("origin_dispatch_id", sa.String(36), nullable=True))
    op.create_index("ix_chat_sessions_workspace_kind", "chat_sessions", ["workspace_id", "kind"])


def downgrade():
    op.drop_index("ix_chat_sessions_workspace_kind", table_name="chat_sessions")
    op.drop_column("chat_sessions", "origin_dispatch_id")
    op.drop_column("chat_sessions", "kind")
