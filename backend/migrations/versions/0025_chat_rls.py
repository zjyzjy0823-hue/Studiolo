"""Enforce workspace isolation on the Core chat tables."""

from alembic import op


revision = "0025_chat_rls"
down_revision = "0024_chat_core_ingest"
branch_labels = None
depends_on = None

CHAT_TABLES = (
    "chat_sessions",
    "chat_session_tombstones",
    "chat_turns",
    "chat_messages",
    "chat_tool_calls",
    "chat_checkpoints",
)


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return

    for table in CHAT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY {table}_workspace_isolation ON {table}
              FOR ALL
              USING (workspace_id = current_setting('app.workspace_id', true))
              WITH CHECK (workspace_id = current_setting('app.workspace_id', true))
        """)


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return

    for table in CHAT_TABLES:
        op.execute(f"DROP POLICY {table}_workspace_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
