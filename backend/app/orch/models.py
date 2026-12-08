from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from ..models import utcnow


class OrchRun(Base):
    __tablename__ = "orch_runs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "client_run_key", name="uq_orch_runs_workspace_client_key"),
        Index("ix_orch_runs_workspace_status_created", "workspace_id", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    initiator_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(200))
    client_run_key: Mapped[str | None] = mapped_column(String(120))
    create_digest: Mapped[str | None] = mapped_column(String(64))
    project_key: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20), default="queued")
    budget_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    summary_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    result_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrchTask(Base):
    __tablename__ = "orch_tasks"
    __table_args__ = (
        UniqueConstraint("workspace_id", "run_id", "task_key", name="uq_orch_tasks_workspace_run_key"),
        Index("ix_orch_tasks_run_status", "run_id", "status"),
        Index("uq_orch_graph_task_identity", "workspace_id", "dev_workspace_id", "workspace_generation", "run_id", "id", unique=True),
        ForeignKeyConstraint(("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
                             name="fk_orch_tasks_tenant_dev_workspace"),
        CheckConstraint("(dev_workspace_id IS NULL AND workspace_generation IS NULL) OR "
                        "(dev_workspace_id IS NOT NULL AND workspace_generation IS NOT NULL AND "
                        "workspace_generation > 0 AND isolation = 'worktree' AND "
                        "dispatch_mode IS NOT NULL AND dispatch_mode = 'outbox')",
                        name="ck_orch_tasks_workspace_binding"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(ForeignKey("orch_runs.id", ondelete="CASCADE"))
    task_key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(200))
    depends_on_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    provider: Mapped[str | None] = mapped_column(String(20))
    isolation: Mapped[str] = mapped_column(String(20), default="worktree", server_default="worktree")
    dispatch_mode: Mapped[str | None] = mapped_column(String(16))
    dev_workspace_id: Mapped[str | None] = mapped_column(String(36))
    workspace_generation: Mapped[int | None] = mapped_column()
    base_sha: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    max_attempts: Mapped[int] = mapped_column(default=2, server_default="2")
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    payload_json: Mapped[object | None] = mapped_column(JSON(none_as_null=True))
    result_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    session_id: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrchDispatch(Base):
    __tablename__ = "orch_dispatches"
    __table_args__ = (
        Index("ix_orch_dispatches_workspace_status", "workspace_id", "status"),
        Index("ix_orch_dispatches_node_lease", "node_id", "lease_expires_at"),
        Index("ix_orch_dispatches_task_attempt", "task_id", "attempt"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(ForeignKey("orch_runs.id", ondelete="CASCADE"))
    task_id: Mapped[str] = mapped_column(ForeignKey("orch_tasks.id", ondelete="CASCADE"))
    attempt: Mapped[int] = mapped_column()
    node_id: Mapped[str] = mapped_column(String(36))
    provider: Mapped[str] = mapped_column(String(20))
    session_id: Mapped[str | None] = mapped_column(String(255))
    worktree_id: Mapped[str | None] = mapped_column(String(64))
    cwd: Mapped[str | None] = mapped_column(String(4096))
    worktree_path: Mapped[str | None] = mapped_column(String(4096))
    base_sha: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="queued")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    result_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OrchDispatchCommand(Base):
    __tablename__ = "orch_dispatch_commands"
    __table_args__ = (Index("ix_orch_command_due", "workspace_id", "state", "available_at"),)

    operation_id: Mapped[str] = mapped_column(ForeignKey("orch_dispatches.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    node_id: Mapped[str] = mapped_column(String(36))
    payload: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(20), default="submitted")
    delivery_fence: Mapped[int] = mapped_column(default=0, server_default="0")
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OrchGate(Base):
    __tablename__ = "orch_gates"
    __table_args__ = (
        Index("ix_orch_gates_run_status", "run_id", "status"),
        Index("ix_orch_gates_workspace_status_created", "workspace_id", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(ForeignKey("orch_runs.id", ondelete="CASCADE"))
    task_id: Mapped[str | None] = mapped_column(ForeignKey("orch_tasks.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))
    risk: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(String(500))
    payload_json: Mapped[object | None] = mapped_column(JSON(none_as_null=True))
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    decision_by: Mapped[int | None] = mapped_column()
    decision_note: Mapped[str | None] = mapped_column(String(500))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
