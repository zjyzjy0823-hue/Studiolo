"""Create the tenant-scoped development workspace / checkout registry."""

from alembic import op
import sqlalchemy as sa


revision = "0029_dev_workspace_registry"
down_revision = "0028_orch_worktree_receipts"
branch_labels = None
depends_on = None

TABLES = ("dev_projects", "dev_workspaces", "dev_checkouts")


def _id():
    return sa.Column("id", sa.String(36), primary_key=True)


def _tenant():
    return sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)


def _created():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)


def _desired_base():
    return (
        sa.Column("desired_base_ref", sa.String(255)),
        sa.Column("desired_base_sha", sa.String(64)),
    )


def upgrade():
    op.create_table(
        "dev_projects", _id(), _tenant(),
        sa.Column("repo_key", sa.String(160), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("default_base_ref", sa.String(255)),
        sa.Column("allowed_node_ids", sa.JSON(), nullable=False),
        _created(),
        sa.UniqueConstraint("workspace_id", "id", name="uq_dev_projects_tenant_id"),
        sa.UniqueConstraint("workspace_id", "repo_key", name="uq_dev_projects_tenant_repo"),
    )
    op.create_table(
        "dev_workspaces", _id(), _tenant(),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("client_key", sa.String(120), nullable=False),
        sa.Column("create_digest", sa.String(64), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("path_policy", sa.String(20), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("desired_node_id", sa.String(36), nullable=False),
        *_desired_base(),
        sa.Column("last_renew_digest", sa.String(64)),
        _created(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "project_id"), ("dev_projects.workspace_id", "dev_projects.id"),
            name="fk_dev_workspaces_tenant_project", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_dev_workspaces_tenant_id"),
        sa.UniqueConstraint("workspace_id", "client_key", name="uq_dev_workspaces_tenant_client"),
        sa.CheckConstraint("generation > 0", name="ck_dev_workspaces_generation"),
        sa.CheckConstraint("path_policy = 'worktree'", name="ck_dev_workspaces_path_policy"),
        sa.CheckConstraint("desired_base_ref IS NOT NULL OR desired_base_sha IS NOT NULL", name="ck_dev_workspaces_base"),
    )
    op.create_index("ix_dev_workspaces_tenant_project", "dev_workspaces", ["workspace_id", "project_id", "id"])

    op.create_table(
        "dev_checkouts", _id(), _tenant(),
        sa.Column("dev_workspace_id", sa.String(36), nullable=False),
        sa.Column("workspace_generation", sa.Integer(), nullable=False),
        sa.Column("dispatch_id", sa.String(36), nullable=False),
        sa.Column("node_id", sa.String(36), nullable=False),
        *_desired_base(),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("observation_seq", sa.BigInteger(), nullable=False),
        sa.Column("observation_digest", sa.String(64)),
        sa.Column("worktree_id", sa.String(64)),
        sa.Column("path_fingerprint", sa.String(64)),
        sa.Column("worktree_path", sa.String(4096)),
        sa.Column("cwd", sa.String(4096)),
        sa.Column("base_sha", sa.String(64)),
        sa.Column("head_sha", sa.String(64)),
        sa.Column("dirty", sa.Boolean()),
        _created(),
        sa.Column("observed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
            name="fk_dev_checkouts_tenant_workspace", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "dispatch_id", name="uq_dev_checkouts_tenant_dispatch"),
        sa.UniqueConstraint("workspace_id", "node_id", "worktree_id", name="uq_dev_checkouts_node_worktree"),
        sa.UniqueConstraint("workspace_id", "node_id", "path_fingerprint", name="uq_dev_checkouts_node_path"),
        sa.CheckConstraint("workspace_generation > 0", name="ck_dev_checkouts_generation"),
        sa.CheckConstraint("observation_seq >= 0", name="ck_dev_checkouts_observation_seq"),
        sa.CheckConstraint("state IN ('reserved', 'ready', 'blocked', 'missing')", name="ck_dev_checkouts_state"),
        sa.CheckConstraint(
            "state != 'ready' OR (worktree_id IS NOT NULL AND worktree_path IS NOT NULL "
            "AND cwd IS NOT NULL AND base_sha IS NOT NULL AND path_fingerprint IS NOT NULL)",
            name="ck_dev_checkouts_ready_evidence",
        ),
    )
    op.create_index("ix_dev_checkouts_tenant_workspace", "dev_checkouts", [
        "workspace_id", "dev_workspace_id", "workspace_generation", "id",
    ])

    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"""
                CREATE POLICY {table}_workspace_isolation ON {table}
                  FOR ALL
                  USING (workspace_id = current_setting('app.workspace_id', true))
                  WITH CHECK (workspace_id = current_setting('app.workspace_id', true))
            """)


def downgrade():
    for table in reversed(TABLES):
        op.drop_table(table)
