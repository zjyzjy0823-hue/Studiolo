"""Persist requested bases and actual worktree receipts."""

from alembic import op
import sqlalchemy as sa


revision = "0028_orch_worktree_receipts"
down_revision = "0027_chat_session_origin"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orch_tasks", sa.Column("base_sha", sa.String(64), nullable=True))
    op.add_column("orch_dispatches", sa.Column("base_sha", sa.String(64), nullable=True))
    op.add_column("orch_dispatches", sa.Column("cwd", sa.String(4096), nullable=True))
    op.add_column("orch_dispatches", sa.Column("worktree_path", sa.String(4096), nullable=True))


def downgrade():
    op.drop_column("orch_dispatches", "worktree_path")
    op.drop_column("orch_dispatches", "cwd")
    op.drop_column("orch_dispatches", "base_sha")
    op.drop_column("orch_tasks", "base_sha")
