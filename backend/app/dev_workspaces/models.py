from datetime import datetime

from sqlalchemy import (
    JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, String, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from ..models import utcnow


class Project(Base):
    __tablename__ = "dev_projects"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_dev_projects_tenant_id"),
        UniqueConstraint("workspace_id", "repo_key", name="uq_dev_projects_tenant_repo"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    repo_key: Mapped[str] = mapped_column(String(160))
    name: Mapped[str] = mapped_column(String(120))
    default_base_ref: Mapped[str | None] = mapped_column(String(255))
    allowed_node_ids: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DevWorkspace(Base):
    __tablename__ = "dev_workspaces"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "project_id"), ("dev_projects.workspace_id", "dev_projects.id"),
            name="fk_dev_workspaces_tenant_project", ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_dev_workspaces_tenant_id"),
        UniqueConstraint("workspace_id", "client_key", name="uq_dev_workspaces_tenant_client"),
        CheckConstraint("generation > 0", name="ck_dev_workspaces_generation"),
        CheckConstraint("path_policy = 'worktree'", name="ck_dev_workspaces_path_policy"),
        CheckConstraint(
            "desired_base_ref IS NOT NULL OR desired_base_sha IS NOT NULL", name="ck_dev_workspaces_base",
        ),
        Index("ix_dev_workspaces_tenant_project", "workspace_id", "project_id", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # This is the account's Fleet tenancy id, not the development workspace id.
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(String(36))
    client_key: Mapped[str] = mapped_column(String(120))
    create_digest: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    path_policy: Mapped[str] = mapped_column(String(20), default="worktree")
    generation: Mapped[int] = mapped_column(default=1)
    # Historic checkout facts survive Fleet node removal. Node ids are scoped/validated
    # by the service rather than cascading on Fleet registry deletion.
    desired_node_id: Mapped[str] = mapped_column(String(36))
    desired_base_ref: Mapped[str | None] = mapped_column(String(255))
    desired_base_sha: Mapped[str | None] = mapped_column(String(64))
    last_renew_digest: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def status(self) -> str:
        return "active" if self.archived_at is None else "archived"


class Checkout(Base):
    __tablename__ = "dev_checkouts"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
            name="fk_dev_checkouts_tenant_workspace", ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "dispatch_id", name="uq_dev_checkouts_tenant_dispatch"),
        UniqueConstraint("workspace_id", "node_id", "worktree_id", name="uq_dev_checkouts_node_worktree"),
        UniqueConstraint("workspace_id", "node_id", "path_fingerprint", name="uq_dev_checkouts_node_path"),
        CheckConstraint("workspace_generation > 0", name="ck_dev_checkouts_generation"),
        CheckConstraint("observation_seq >= 0", name="ck_dev_checkouts_observation_seq"),
        CheckConstraint("state IN ('reserved', 'ready', 'blocked', 'missing')", name="ck_dev_checkouts_state"),
        CheckConstraint(
            "state != 'ready' OR (worktree_id IS NOT NULL AND worktree_path IS NOT NULL "
            "AND cwd IS NOT NULL AND base_sha IS NOT NULL AND path_fingerprint IS NOT NULL)",
            name="ck_dev_checkouts_ready_evidence",
        ),
        Index("ix_dev_checkouts_tenant_workspace", "workspace_id", "dev_workspace_id", "workspace_generation", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    dev_workspace_id: Mapped[str] = mapped_column(String(36))
    workspace_generation: Mapped[int] = mapped_column()
    dispatch_id: Mapped[str] = mapped_column(String(36))
    node_id: Mapped[str] = mapped_column(String(36))
    desired_base_ref: Mapped[str | None] = mapped_column(String(255))
    desired_base_sha: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="reserved")
    observation_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    observation_digest: Mapped[str | None] = mapped_column(String(64))
    worktree_id: Mapped[str | None] = mapped_column(String(64))
    path_fingerprint: Mapped[str | None] = mapped_column(String(64))
    worktree_path: Mapped[str | None] = mapped_column(String(4096))
    cwd: Mapped[str | None] = mapped_column(String(4096))
    base_sha: Mapped[str | None] = mapped_column(String(64))
    head_sha: Mapped[str | None] = mapped_column(String(64))
    dirty: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))



class WorkspaceControlLease(Base):
    """One durable writer fence per registered workspace. Never stores terminal input."""
    __tablename__ = "dev_workspace_control_leases"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
            name="fk_dev_control_tenant_workspace", ondelete="CASCADE",
        ),
        CheckConstraint("fence > 0 AND fence <= 9007199254740991", name="ck_dev_control_fence"),
        CheckConstraint("workspace_generation > 0", name="ck_dev_control_generation"),
        Index("ix_dev_control_owner", "workspace_id", "client_connection_id"),
    )

    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dev_workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_generation: Mapped[int] = mapped_column()
    dispatch_id: Mapped[str] = mapped_column(String(36))
    checkout_id: Mapped[str] = mapped_column(String(36))
    node_id: Mapped[str] = mapped_column(String(36))
    node_connection_id: Mapped[str] = mapped_column(String(36))
    node_epoch: Mapped[str] = mapped_column(String(64))
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    client_connection_id: Mapped[str] = mapped_column(String(36))
    fence: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkspaceGraph(Base):
    """The editable document; execution evidence never lives in this JSON."""
    __tablename__ = "dev_workspace_graphs"
    __table_args__ = (
        ForeignKeyConstraint(("workspace_id", "dev_workspace_id"), ("dev_workspaces.workspace_id", "dev_workspaces.id"),
                             name="fk_dev_graph_tenant_workspace", ondelete="CASCADE"),
        CheckConstraint("generation > 0 AND revision >= 1", name="ck_dev_graph_revision"),
    )
    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dev_workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column()
    node_count: Mapped[int] = mapped_column()
    nodes_json: Mapped[list[dict]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WorkspaceGraphRun(Base):
    """An immutable, single human confirmation; retries remain attempts of this task."""
    __tablename__ = "dev_workspace_graph_runs"
    __table_args__ = (
        ForeignKeyConstraint(("workspace_id", "dev_workspace_id", "generation"),
                             ("dev_workspace_graphs.workspace_id", "dev_workspace_graphs.dev_workspace_id",
                              "dev_workspace_graphs.generation"), name="fk_dev_graph_run_generation", ondelete="CASCADE"),
        ForeignKeyConstraint(("workspace_id", "source_ticket_id"), ("dev_inbox_tickets.workspace_id", "dev_inbox_tickets.id"),
                             name="fk_dev_graph_run_ticket"),
        ForeignKeyConstraint(("workspace_id", "dev_workspace_id", "generation", "run_id", "task_id"),
                             ("orch_tasks.workspace_id", "orch_tasks.dev_workspace_id", "orch_tasks.workspace_generation",
                              "orch_tasks.run_id", "orch_tasks.id"), name="fk_dev_graph_run_bound_task", ondelete="CASCADE"),
        Index("ix_dev_graph_ticket_runs", "workspace_id", "source_ticket_id", "created_at"),
    )
    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dev_workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation: Mapped[int] = mapped_column(primary_key=True)
    action_node_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_ticket_id: Mapped[str | None] = mapped_column(String(36))
    graph_revision: Mapped[int] = mapped_column()
    title: Mapped[str] = mapped_column(String(200))
    run_id: Mapped[str] = mapped_column(ForeignKey("orch_runs.id", ondelete="CASCADE"), unique=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("orch_tasks.id", ondelete="CASCADE"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
