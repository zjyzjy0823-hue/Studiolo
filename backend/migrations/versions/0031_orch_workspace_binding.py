"""Bind each registered task to an immutable tenant workspace generation."""

from alembic import op
import sqlalchemy as sa


revision = "0031_orch_workspace_binding"
down_revision = "0030_orch_dispatch_outbox"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("orch_tasks") as batch:
        batch.add_column(sa.Column("dev_workspace_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("workspace_generation", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_orch_tasks_tenant_dev_workspace", "dev_workspaces",
                                 ["workspace_id", "dev_workspace_id"], ["workspace_id", "id"])
        batch.create_check_constraint("ck_orch_tasks_workspace_binding",
                                      "(dev_workspace_id IS NULL AND workspace_generation IS NULL) OR "
                                      "(dev_workspace_id IS NOT NULL AND workspace_generation IS NOT NULL AND "
                                      "workspace_generation > 0 AND isolation = 'worktree' AND "
                                      "dispatch_mode IS NOT NULL AND dispatch_mode = 'outbox')")


def downgrade():
    with op.batch_alter_table("orch_tasks") as batch:
        batch.drop_constraint("ck_orch_tasks_workspace_binding", type_="check")
        batch.drop_constraint("fk_orch_tasks_tenant_dev_workspace", type_="foreignkey")
        batch.drop_column("workspace_generation")
        batch.drop_column("dev_workspace_id")
