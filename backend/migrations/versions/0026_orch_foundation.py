"""Create the Core orchestration tables and enforce workspace RLS."""

from alembic import op
import sqlalchemy as sa


revision = "0026_orch_foundation"
down_revision = "0025_chat_rls"
branch_labels = None
depends_on = None

TABLES = ("orch_runs", "orch_tasks", "orch_dispatches", "orch_gates")


def _id():
    return sa.Column("id", sa.String(36), primary_key=True)


def _workspace_id():
    return sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)


def _run_id():
    return sa.Column("run_id", sa.String(36), sa.ForeignKey("orch_runs.id", ondelete="CASCADE"), nullable=False)


def _task_id(*, nullable=False):
    return sa.Column("task_id", sa.String(36), sa.ForeignKey("orch_tasks.id", ondelete="CASCADE"), nullable=nullable)


def _timestamp(name, *, nullable=False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _json(name):
    return sa.Column(name, sa.JSON(none_as_null=True), nullable=True)


def upgrade():
    op.create_table(
        "orch_runs",
        _id(),
        _workspace_id(),
        sa.Column("initiator_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("client_run_key", sa.String(120), nullable=True),
        sa.Column("project_key", sa.String(120), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        _json("budget_json"),
        _json("summary_json"),
        _json("result_json"),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("finished_at", nullable=True),
        sa.UniqueConstraint("workspace_id", "client_run_key", name="uq_orch_runs_workspace_client_key"),
    )
    op.create_index("ix_orch_runs_workspace_id", "orch_runs", ["workspace_id"])
    op.create_index("ix_orch_runs_workspace_status_created", "orch_runs", ["workspace_id", "status", "created_at"])

    op.create_table(
        "orch_tasks",
        _id(),
        _workspace_id(),
        _run_id(),
        sa.Column("task_key", sa.String(64), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("depends_on_json", sa.JSON(), nullable=False),
        sa.Column("provider", sa.String(20), nullable=True),
        sa.Column("isolation", sa.String(20), nullable=False, server_default="worktree"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _json("payload_json"),
        _json("result_json"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("session_id", sa.String(255), nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("finished_at", nullable=True),
        sa.UniqueConstraint("workspace_id", "run_id", "task_key", name="uq_orch_tasks_workspace_run_key"),
    )
    op.create_index("ix_orch_tasks_run_status", "orch_tasks", ["run_id", "status"])

    op.create_table(
        "orch_dispatches",
        _id(),
        _workspace_id(),
        _run_id(),
        _task_id(),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("node_id", sa.String(36), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("session_id", sa.String(255), nullable=True),
        sa.Column("worktree_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        _timestamp("lease_expires_at", nullable=True),
        _timestamp("started_at", nullable=True),
        _timestamp("ended_at", nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        _json("result_json"),
        _timestamp("created_at"),
        _timestamp("updated_at"),
    )
    op.create_index("ix_orch_dispatches_workspace_status", "orch_dispatches", ["workspace_id", "status"])
    op.create_index("ix_orch_dispatches_node_lease", "orch_dispatches", ["node_id", "lease_expires_at"])
    op.create_index("ix_orch_dispatches_task_attempt", "orch_dispatches", ["task_id", "attempt"])

    op.create_table(
        "orch_gates",
        _id(),
        _workspace_id(),
        _run_id(),
        _task_id(nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("risk", sa.String(20), nullable=False),
        sa.Column("summary", sa.String(500), nullable=False),
        _json("payload_json"),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("decision_by", sa.Integer(), nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        _timestamp("expires_at", nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("decided_at", nullable=True),
        _json("result_json"),
    )
    op.create_index("ix_orch_gates_run_status", "orch_gates", ["run_id", "status"])
    op.create_index("ix_orch_gates_workspace_status_created", "orch_gates", ["workspace_id", "status", "created_at"])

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
    # Dropping each new table also drops its indexes and RLS policy.
    for table in reversed(TABLES):
        op.drop_table(table)
