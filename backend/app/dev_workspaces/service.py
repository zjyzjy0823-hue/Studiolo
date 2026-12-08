"""The caller owns Fleet tenancy, the surrounding transaction, and any external action."""

import hashlib
import json
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import AgentNode, utcnow
from ..tenancy import current_workspace
from .models import Checkout, DevWorkspace, Project
from .schemas import CheckoutObservation, GitSha, ProjectInput, RenewInput, WorkspaceInput, receipt_path_fingerprint


class RegistryError(ValueError):
    def __init__(self, status_code: int, code: str):
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def _require_scope(workspace_id: str) -> None:
    if current_workspace.get() != workspace_id or not workspace_id:
        raise RegistryError(404, "workspace_not_found")


def _digest(payload: BaseModel) -> str:
    encoded = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _insert_once(db: Session, model, keys: tuple[str, ...], **values) -> bool:
    # A real INSERT, not an outermost SQLite SAVEPOINT, so caller rollback always undoes it.
    constructor = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = constructor(model).values(**values).on_conflict_do_nothing(index_elements=list(keys))
    return db.execute(stmt.returning(model.id)).scalar_one_or_none() is not None


def _node(db: Session, workspace_id: str, node_id: str, *, lock: bool = False) -> AgentNode:
    stmt = select(AgentNode).where(
        AgentNode.workspace_id == workspace_id, AgentNode.id == node_id, AgentNode.revoked_at.is_(None),
    ).execution_options(populate_existing=True)
    node = db.scalar(stmt.with_for_update(read=True) if lock else stmt)
    if node is None:
        raise RegistryError(404, "node_not_found")
    return node


def _limit(rows: list, limit: int):
    return rows[:limit], rows[limit - 1].id if len(rows) > limit else None


def get_project(db: Session, workspace_id: str, project_id: str) -> Project:
    _require_scope(workspace_id)
    project = db.scalar(select(Project).where(Project.workspace_id == workspace_id, Project.id == project_id))
    if project is None:
        raise RegistryError(404, "project_not_found")
    return project


def list_projects(db: Session, workspace_id: str, *, cursor: str | None, limit: int):
    _require_scope(workspace_id)
    query = select(Project).where(Project.workspace_id == workspace_id)
    if cursor:
        query = query.where(Project.id > cursor)
    return _limit(list(db.scalars(query.order_by(Project.id).limit(limit + 1))), limit)


def list_execution_hosts(
    db: Session, tenant: str, project_id: str, *, node_id: str | None, cursor: str | None, limit: int,
) -> tuple[list[dict], str | None]:
    """Enumerate permitted registrations only. Stored presence/probes are not routing evidence."""
    project = get_project(db, tenant, project_id)
    query = select(AgentNode.id, AgentNode.name, AgentNode.platform).where(
        AgentNode.workspace_id == tenant, AgentNode.revoked_at.is_(None),
    )
    if project.allowed_node_ids:
        query = query.where(AgentNode.id.in_(project.allowed_node_ids))
    if node_id:
        query = query.where(AgentNode.id == node_id)
    if cursor:
        query = query.where(AgentNode.id > cursor)
    rows, next_cursor = _limit(list(db.execute(query.order_by(AgentNode.id).limit(limit + 1))), limit)
    return [{"node_id": row.id, "name": row.name, "platform": row.platform} for row in rows], next_cursor


def create_project(db: Session, workspace_id: str, payload: ProjectInput) -> tuple[Project, bool]:
    _require_scope(workspace_id)
    nodes = [str(node_id) for node_id in payload.allowed_node_ids]
    query = select(Project).where(Project.workspace_id == workspace_id, Project.repo_key == payload.repo_key)
    project = db.scalar(query)
    created = False
    if project is None:
        for node_id in nodes:
            _node(db, workspace_id, node_id)
        created = _insert_once(
            db, Project, ("workspace_id", "repo_key"), id=str(uuid4()), workspace_id=workspace_id,
            repo_key=payload.repo_key, name=payload.name, default_base_ref=payload.default_base_ref,
            allowed_node_ids=nodes,
        )
        project = db.scalars(query).one()
    if (project.name, project.default_base_ref, project.allowed_node_ids) != (payload.name, payload.default_base_ref, nodes):
        raise RegistryError(409, "project_definition_conflict")
    return project, created


def _desired_target(
    db: Session, project: Project, node_id: str, base_ref: str | None, base_sha: str | None,
) -> tuple[str | None, str | None]:
    _node(db, project.workspace_id, node_id, lock=True)
    if project.allowed_node_ids and node_id not in project.allowed_node_ids:
        raise RegistryError(409, "node_not_allowed_for_project")
    if base_ref is None and base_sha is None:
        base_ref = project.default_base_ref
    if base_ref is None and base_sha is None:
        raise RegistryError(422, "base_required")
    return base_ref, base_sha


def get_workspace(db: Session, workspace_id: str, dev_workspace_id: str, *, lock: bool = False) -> DevWorkspace:
    _require_scope(workspace_id)
    tenant_row = (DevWorkspace.workspace_id == workspace_id, DevWorkspace.id == dev_workspace_id)
    query = select(DevWorkspace).where(*tenant_row).execution_options(populate_existing=True)
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            # SELECT FOR UPDATE is unavailable. Acquire SQLite's writer lock before reading.
            db.execute(update(DevWorkspace).where(*tenant_row).values(
                generation=DevWorkspace.generation, updated_at=DevWorkspace.updated_at,
            ).execution_options(synchronize_session=False))
        else:
            query = query.with_for_update()
    workspace = db.scalar(query)
    if workspace is None:
        raise RegistryError(404, "workspace_not_found")
    return workspace


def list_workspaces(
    db: Session, workspace_id: str, *, project_id: str | None, include_archived: bool, cursor: str | None, limit: int,
):
    _require_scope(workspace_id)
    query = select(DevWorkspace).where(DevWorkspace.workspace_id == workspace_id)
    if project_id:
        get_project(db, workspace_id, project_id)
        query = query.where(DevWorkspace.project_id == project_id)
    if not include_archived:
        query = query.where(DevWorkspace.archived_at.is_(None))
    if cursor:
        query = query.where(DevWorkspace.id > cursor)
    return _limit(list(db.scalars(query.order_by(DevWorkspace.id).limit(limit + 1))), limit)


def create_workspace(db: Session, workspace_id: str, payload: WorkspaceInput) -> tuple[DevWorkspace, bool]:
    _require_scope(workspace_id)
    digest = _digest(payload)
    query = select(DevWorkspace).where(
        DevWorkspace.workspace_id == workspace_id, DevWorkspace.client_key == payload.client_key,
    )
    workspace = db.scalar(query)
    created = False
    if workspace is None:
        project = get_project(db, workspace_id, str(payload.project_id))
        node_id = str(payload.desired_node_id)
        base_ref, base_sha = _desired_target(db, project, node_id, payload.desired_base_ref, payload.desired_base_sha)
        created = _insert_once(
            db, DevWorkspace, ("workspace_id", "client_key"), id=str(uuid4()), workspace_id=workspace_id,
            project_id=project.id, client_key=payload.client_key, create_digest=digest, name=payload.name,
            desired_node_id=node_id, desired_base_ref=base_ref, desired_base_sha=base_sha,
            path_policy=payload.path_policy, generation=1,
        )
        workspace = db.scalars(query).one()
    if workspace.create_digest != digest:
        raise RegistryError(409, "workspace_create_conflict")
    return workspace, created


def archive_workspace(db: Session, workspace_id: str, dev_workspace_id: str, expected_generation: int) -> DevWorkspace:
    workspace = get_workspace(db, workspace_id, dev_workspace_id, lock=True)
    if expected_generation != workspace.generation:
        raise RegistryError(409, "stale_generation")
    if workspace.archived_at is None:
        workspace.archived_at = utcnow()
        db.flush()
    return workspace


def renew_workspace(db: Session, workspace_id: str, dev_workspace_id: str, payload: RenewInput) -> DevWorkspace:
    """Move the desired intent to a new generation. No process, checkout or file is moved/deleted."""
    workspace = get_workspace(db, workspace_id, dev_workspace_id, lock=True)
    digest = _digest(payload)
    if (workspace.generation == payload.expected_generation + 1 and workspace.last_renew_digest == digest
            and workspace.archived_at is None):
        return workspace
    if workspace.generation != payload.expected_generation:
        raise RegistryError(409, "stale_generation")
    if workspace.generation == 2_147_483_647:
        raise RegistryError(409, "generation_limit")
    project = get_project(db, workspace_id, workspace.project_id)
    node_id = str(payload.desired_node_id)
    base_ref, base_sha = _desired_target(db, project, node_id, payload.desired_base_ref, payload.desired_base_sha)
    workspace.generation += 1
    workspace.desired_node_id = node_id
    workspace.desired_base_ref = base_ref
    workspace.desired_base_sha = base_sha
    workspace.archived_at = None
    workspace.last_renew_digest = digest
    db.flush()
    return workspace


def require_active_workspace(
    db: Session, workspace_id: str, dev_workspace_id: str, *, workspace_generation: int, node_id: str,
) -> DevWorkspace:
    workspace = get_workspace(db, workspace_id, dev_workspace_id, lock=True)
    if workspace_generation != workspace.generation:
        raise RegistryError(409, "stale_generation")
    if workspace.archived_at is not None:
        raise RegistryError(409, "workspace_archived")
    if workspace.desired_node_id != node_id:
        raise RegistryError(409, "workspace_node_mismatch")
    _node(db, workspace_id, node_id, lock=True)
    return workspace


_git_sha = TypeAdapter(GitSha)


def _effective_base(workspace: DevWorkspace, requested_base_sha: str | None) -> str | None:
    if requested_base_sha is None:
        return workspace.desired_base_sha
    try:
        pin = _git_sha.validate_python(requested_base_sha)
    except ValidationError as exc:
        raise RegistryError(422, "invalid_base_sha") from exc
    if workspace.desired_base_sha is not None and pin != workspace.desired_base_sha:
        raise RegistryError(409, "base_mismatch")
    return pin


def bind_checkout(
    db: Session, workspace_id: str, dev_workspace_id: str, *, workspace_generation: int, node_id: str,
    dispatch_id: str, requested_base_sha: str | None = None,
) -> Checkout:
    """Reserve a unique checkout for a dispatch before a worker can see the durable command."""
    workspace = require_active_workspace(
        db, workspace_id, dev_workspace_id, workspace_generation=workspace_generation, node_id=node_id,
    )
    base = _effective_base(workspace, requested_base_sha)
    _insert_once(
        db, Checkout, ("workspace_id", "dispatch_id"), id=str(uuid4()), workspace_id=workspace_id,
        dev_workspace_id=dev_workspace_id, dispatch_id=dispatch_id, node_id=node_id, workspace_generation=workspace_generation,
        desired_base_ref=workspace.desired_base_ref, desired_base_sha=base, state="reserved", observation_seq=0,
    )
    checkout = db.scalars(select(Checkout).where(
        Checkout.workspace_id == workspace_id, Checkout.dispatch_id == dispatch_id,
    )).one()
    if (checkout.dev_workspace_id, checkout.workspace_generation, checkout.node_id,
            checkout.desired_base_ref, checkout.desired_base_sha) != (
            dev_workspace_id, workspace_generation, node_id, workspace.desired_base_ref, base):
        raise RegistryError(409, "dispatch_checkout_conflict")
    return checkout


def _physical_owner_conflict(db: Session, checkout: Checkout, worktree_id: str, fingerprint: str) -> bool:
    return db.scalar(select(Checkout.id).where(
        Checkout.workspace_id == checkout.workspace_id, Checkout.node_id == checkout.node_id, Checkout.id != checkout.id,
        or_(Checkout.worktree_id == worktree_id, Checkout.path_fingerprint == fingerprint),
    ).limit(1)) is not None


def _record_ready(db: Session, checkout: Checkout, evidence: CheckoutObservation, at: datetime, digest: str) -> None:
    fingerprint = receipt_path_fingerprint(evidence.worktree_path, evidence.cwd)
    worktree_id = evidence.worktree_id
    if checkout.desired_base_sha is not None and checkout.desired_base_sha != evidence.base_sha:
        raise RegistryError(409, "base_mismatch")
    if checkout.worktree_id is not None and (checkout.worktree_id, checkout.path_fingerprint, checkout.base_sha) != (
        worktree_id, fingerprint, evidence.base_sha,
    ):
        raise RegistryError(409, "checkout_identity_conflict")
    if _physical_owner_conflict(db, checkout, worktree_id, fingerprint):
        raise RegistryError(409, "physical_checkout_already_bound")
    try:
        # Preserve the outer dispatch transaction if an independent workspace claims the same physical
        # resource concurrently. The unique indexes arbitrate the race, including the first report.
        with db.begin_nested():
            checkout.worktree_id, checkout.path_fingerprint = worktree_id, fingerprint
            checkout.worktree_path, checkout.cwd, checkout.base_sha = evidence.worktree_path, evidence.cwd, evidence.base_sha
            checkout.head_sha, checkout.dirty = evidence.head_sha, evidence.dirty
            checkout.state, checkout.observation_seq, checkout.observation_digest = evidence.state, evidence.observation_seq, digest
            checkout.observed_at = at
            db.flush()
    except IntegrityError as exc:
        if _physical_owner_conflict(db, checkout, worktree_id, fingerprint):
            raise RegistryError(409, "physical_checkout_already_bound") from exc
        raise


def record_checkout(
    db: Session, workspace_id: str, checkout_id: str, *, node_id: str, observation: CheckoutObservation,
) -> tuple[Checkout, bool]:
    """Apply observation after caller admission of the durable attempt and its current lease."""
    _require_scope(workspace_id)
    query = select(Checkout).where(
        Checkout.workspace_id == workspace_id, Checkout.id == checkout_id, Checkout.node_id == node_id,
    ).execution_options(populate_existing=True)
    checkout = db.scalar(query)
    if checkout is None:
        raise RegistryError(404, "checkout_not_found")
    require_active_workspace(
        db, workspace_id, checkout.dev_workspace_id, workspace_generation=observation.workspace_generation, node_id=node_id,
    )
    checkout = db.scalars(query).one()
    if checkout.workspace_generation != observation.workspace_generation:
        raise RegistryError(409, "stale_generation")
    digest = _digest(observation)
    if observation.observation_seq < checkout.observation_seq:
        raise RegistryError(409, "stale_observation")
    if observation.observation_seq == checkout.observation_seq:
        if digest != checkout.observation_digest:
            raise RegistryError(409, "observation_conflict")
        return checkout, False

    at = utcnow()
    if observation.state == "ready":
        _record_ready(db, checkout, observation, at, digest)
    else:
        checkout.state, checkout.observation_seq, checkout.observation_digest = observation.state, observation.observation_seq, digest
        checkout.observed_at = at
        db.flush()
    return checkout, True


def list_checkouts(
    db: Session, workspace_id: str, dev_workspace_id: str, *, cursor: str | None, limit: int,
    dispatch_id: str | None = None,
) -> tuple[DevWorkspace, list[Checkout], str | None]:
    workspace = get_workspace(db, workspace_id, dev_workspace_id)
    query = select(Checkout).where(Checkout.workspace_id == workspace_id, Checkout.dev_workspace_id == workspace.id)
    if dispatch_id is not None:
        query = query.where(Checkout.dispatch_id == dispatch_id)
    if cursor:
        query = query.where(Checkout.id > cursor)
    rows, next_cursor = _limit(list(db.scalars(query.order_by(Checkout.id).limit(limit + 1))), limit)
    return workspace, rows, next_cursor
