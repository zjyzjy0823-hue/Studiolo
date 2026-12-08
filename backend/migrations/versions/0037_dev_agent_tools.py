"""Revocable, purpose-specific Core credentials and tenant-private tool receipts."""
import sqlalchemy as sa
from alembic import op

revision = "0037_dev_agent_tools"
down_revision = "0036_workspace_graph"
branch_labels = None
depends_on = None


def upgrade():
    grant, calls = "dev_agent_tool_grants", "dev_agent_tool_calls"
    def workspace():
        return sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    op.create_table(grant, sa.Column("id", sa.String(36), primary_key=True), workspace(),
                    sa.Column("agent_id", sa.String(36), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("secret_hash", sa.String(64), nullable=False),
                    sa.Column("scopes", sa.JSON(), nullable=False), sa.Column("dev_workspace_ids", sa.JSON(), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
                    sa.Column("revoked_at", sa.DateTime(timezone=True)))
    op.create_index("ix_dev_tool_grant_owner", grant, ["workspace_id", "agent_id"])
    op.create_table(calls, sa.Column("id", sa.String(36), primary_key=True), workspace(),
                    sa.Column("agent_id", sa.String(36), nullable=False), sa.Column("grant_id", sa.String(36), nullable=False),
                    sa.Column("operation", sa.String(40), nullable=False), sa.Column("request_key", sa.String(36)),
                    sa.Column("body_hash", sa.String(64)), sa.Column("outcome", sa.String(40), nullable=False),
                    sa.Column("receipt", sa.JSON()), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.UniqueConstraint("workspace_id", "agent_id", "operation", "request_key", name="uq_dev_tool_agent_request"))
    op.create_index("ix_dev_tool_audit", calls, ["workspace_id", "grant_id", "created_at"])
    if op.get_bind().dialect.name == "postgresql":
        for table in (grant, calls):
            clause = "workspace_id = current_setting('app.workspace_id', true)"
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY workspace_scope ON {table} USING ({clause}) WITH CHECK ({clause})")


def downgrade():
    op.drop_table("dev_agent_tool_calls")
    op.drop_table("dev_agent_tool_grants")
