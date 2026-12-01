"""Create the Core chat history and ingest tombstone tables."""

from alembic import op
import sqlalchemy as sa


revision = "0024_chat_core_ingest"
down_revision = "0023_space_sync_candidates"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("node_id", sa.String(36), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("external_session_id", sa.String(255), nullable=False),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("cwd", sa.String(1024), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("head_epoch", sa.String(64), nullable=False),
        sa.Column("head_node_seq", sa.BigInteger, nullable=False),
        sa.Column("last_turn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "node_id", "provider", "external_session_id", name="uq_chat_sessions_node_session"),
    )
    op.create_index("ix_chat_sessions_workspace_id", "chat_sessions", ["workspace_id"])
    op.create_index("ix_chat_sessions_workspace_last_turn", "chat_sessions", ["workspace_id", sa.text("last_turn_at DESC")])

    op.create_table(
        "chat_session_tombstones",
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("node_id", sa.String(36), primary_key=True),
        sa.Column("provider", sa.String(20), primary_key=True),
        sa.Column("external_session_id", sa.String(255), primary_key=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_by", sa.String(36), nullable=False),
    )

    op.create_table(
        "chat_turns",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("turn_id", sa.String(64), nullable=False),
        sa.Column("dispatch_id", sa.String(36), nullable=True),
        sa.Column("participant_id", sa.String(64), nullable=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("usage_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("node_epoch", sa.String(64), nullable=False),
        sa.Column("node_seq", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "session_id", "turn_id", name="uq_chat_turns_session_turn"),
    )
    op.create_index("ix_chat_turns_session_started", "chat_turns", ["session_id", "started_at"])
    op.create_index("ix_chat_turns_workspace_dispatch", "chat_turns", ["workspace_id", "dispatch_id"])

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("turn_id", sa.String(64), nullable=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("message_key", sa.String(128), nullable=False),
        sa.Column("text", sa.Text, nullable=False, server_default=""),
        sa.Column("thought", sa.Text, nullable=False, server_default=""),
        sa.Column("attachments_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("system_events_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("is_partial", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("node_epoch", sa.String(64), nullable=False),
        sa.Column("node_seq", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "session_id", "message_key", name="uq_chat_messages_session_message"),
    )
    op.create_index("ix_chat_messages_session_node_seq", "chat_messages", ["session_id", "node_seq"])
    op.create_index("ix_chat_messages_workspace_created", "chat_messages", ["workspace_id", "created_at"])

    op.create_table(
        "chat_tool_calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("turn_id", sa.String(64), nullable=False),
        sa.Column("call_id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("input_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("output_preview", sa.Text, nullable=True),
        sa.Column("output_blob_id", sa.String(36), nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=True),
        sa.Column("meta_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("node_epoch", sa.String(64), nullable=False),
        sa.Column("node_seq", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("workspace_id", "session_id", "turn_id", "call_id", name="uq_chat_tool_calls_session_call"),
    )

    op.create_table(
        "chat_checkpoints",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("turn_id", sa.String(64), nullable=False),
        sa.Column("checkpoint_id", sa.String(64), nullable=False),
        sa.Column("cwd", sa.String(1024), nullable=False),
        sa.Column("before_tree", sa.String(64), nullable=True),
        sa.Column("after_tree", sa.String(64), nullable=True),
        sa.Column("summary_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("reverted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "session_id", "checkpoint_id", name="uq_chat_checkpoints_session_checkpoint"),
    )


def downgrade():
    op.drop_table("chat_checkpoints")
    op.drop_table("chat_tool_calls")
    op.drop_table("chat_messages")
    op.drop_table("chat_turns")
    op.drop_table("chat_session_tombstones")
    op.drop_table("chat_sessions")
