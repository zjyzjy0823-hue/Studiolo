"""Persist generation-scoped draft documents and confirmed graph-node provenance."""
from alembic import op
import sqlalchemy as sa

revision = "0036_workspace_graph"
down_revision = "0035_dev_inbox_metadata"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orch_runs", sa.Column("create_digest", sa.String(64)))
    op.create_table(
        "dev_workspace_graphs",
        sa.Column("workspace_id", sa.String(36), primary_key=True),
        sa.Column("dev_workspace_id", sa.String(36), primary_key=True),
        sa.Column("generation", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("node_count", sa.Integer(), nullable=False),
        sa.Column("nodes_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "dev_workspace_id"], ["dev_workspaces.workspace_id", "dev_workspaces.id"],
                                name="fk_dev_graph_tenant_workspace", ondelete="CASCADE"),
        sa.CheckConstraint("generation > 0 AND revision >= 1", name="ck_dev_graph_revision"),
    )
    op.create_index("uq_orch_graph_task_identity", "orch_tasks",
                    ["workspace_id", "dev_workspace_id", "workspace_generation", "run_id", "id"], unique=True)
    op.create_table(
        "dev_workspace_graph_runs",
        sa.Column("workspace_id", sa.String(36), primary_key=True),
        sa.Column("dev_workspace_id", sa.String(36), primary_key=True),
        sa.Column("generation", sa.Integer(), primary_key=True),
        sa.Column("action_node_id", sa.String(36), primary_key=True),
        sa.Column("source_ticket_id", sa.String(36)),
        sa.Column("graph_revision", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("orch_runs.id", ondelete="CASCADE"), unique=True, nullable=False),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("orch_tasks.id", ondelete="CASCADE"), unique=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "dev_workspace_id", "generation"],
                                ["dev_workspace_graphs.workspace_id", "dev_workspace_graphs.dev_workspace_id",
                                 "dev_workspace_graphs.generation"], name="fk_dev_graph_run_generation", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id", "dev_workspace_id", "generation", "run_id", "task_id"],
                                ["orch_tasks.workspace_id", "orch_tasks.dev_workspace_id", "orch_tasks.workspace_generation",
                                 "orch_tasks.run_id", "orch_tasks.id"], name="fk_dev_graph_run_bound_task", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id", "source_ticket_id"], ["dev_inbox_tickets.workspace_id", "dev_inbox_tickets.id"],
                                name="fk_dev_graph_run_ticket"),
    )
    op.create_index("ix_dev_graph_ticket_runs", "dev_workspace_graph_runs", ["workspace_id","source_ticket_id","created_at"])
    if op.get_bind().dialect.name == "postgresql":
        for table in ("dev_workspace_graphs", "dev_workspace_graph_runs"):
            scope = "workspace_id = current_setting('app.workspace_id', true)"
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY workspace_scope ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    op.drop_table("dev_workspace_graph_runs")
    op.drop_index("uq_orch_graph_task_identity", table_name="orch_tasks")
    op.drop_table("dev_workspace_graphs")
    op.drop_column("orch_runs", "create_digest")
