"""Persist V2 dispatch commands and their delivery fences."""

from alembic import op
import sqlalchemy as sa


revision = "0030_orch_dispatch_outbox"
# Isolated development base. Integration linearizes this after 0029.
down_revision = "0029_dev_workspace_registry"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orch_tasks", sa.Column("dispatch_mode", sa.String(16), nullable=True))
    op.create_table(
        "orch_dispatch_commands",
        sa.Column("operation_id", sa.String(36), sa.ForeignKey("orch_dispatches.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("node_id", sa.String(36), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("delivery_fence", sa.Integer, nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_orch_command_due", "orch_dispatch_commands", ["workspace_id", "state", "available_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE orch_dispatch_commands ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE orch_dispatch_commands FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY orch_dispatch_commands_workspace_isolation ON orch_dispatch_commands
            USING (workspace_id = current_setting('app.workspace_id', true))
            WITH CHECK (workspace_id = current_setting('app.workspace_id', true))
        """)


def downgrade():
    op.drop_index("ix_orch_command_due", table_name="orch_dispatch_commands")
    op.drop_table("orch_dispatch_commands")
    op.drop_column("orch_tasks", "dispatch_mode")
