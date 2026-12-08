"""Persist exclusive, generation- and connection-bound workspace control leases."""
from alembic import op
import sqlalchemy as sa

revision = "0032_workspace_control_lease"
down_revision = "0031_orch_workspace_binding"
branch_labels = None
depends_on = None

TABLE = "dev_workspace_control_leases"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("workspace_id", sa.String(36), primary_key=True),
        sa.Column("dev_workspace_id", sa.String(36), primary_key=True),
        sa.Column("workspace_generation", sa.Integer(), nullable=False),
        sa.Column("dispatch_id", sa.String(36), nullable=False),
        sa.Column("checkout_id", sa.String(36), nullable=False),
        sa.Column("node_id", sa.String(36), nullable=False),
        sa.Column("node_connection_id", sa.String(36), nullable=False),
        sa.Column("node_epoch", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_connection_id", sa.String(36), nullable=False),
        sa.Column("fence", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
            name="fk_dev_control_tenant_workspace", ondelete="CASCADE",
        ),
        sa.CheckConstraint("fence > 0 AND fence <= 9007199254740991", name="ck_dev_control_fence"),
        sa.CheckConstraint("workspace_generation > 0", name="ck_dev_control_generation"),
    )
    op.create_index("ix_dev_control_owner", TABLE, ["workspace_id", "client_connection_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
        clause = "workspace_id = current_setting('app.workspace_id', true)"
        op.execute(f"CREATE POLICY workspace_scope ON {TABLE} USING ({clause}) WITH CHECK ({clause})")


def downgrade():
    op.drop_table(TABLE)
