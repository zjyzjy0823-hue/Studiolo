"""Authoritative exclusive writer state for a registered workspace."""
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..fleet.hub import WORKSPACE_CONTROL_V1 as CONTROL_FEATURE
from ..models import utcnow
from ..utils.time import aware_utc, iso_utc
from .models import WorkspaceControlLease
from .schemas import Generation, _Input
from .service import RegistryError, get_workspace
from .session_recovery import Recovery, get_session


LEASE_SECONDS = 30
MAX_FENCE = 2**53 - 1


class Target(_Input):
    dev_workspace_id: UUID
    dispatch_id: UUID
    workspace_generation: Generation


class TerminalReadFrame(Target):
    type: Literal["TerminalOutput", "TerminalClosed"]
    checkout_id: UUID
    node_epoch: str = Field(min_length=1, max_length=64)
    terminal_id: str = Field(pattern=r"^term-[a-f0-9]{32}$")
    provider: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=256)
    data: str | None = Field(default=None, max_length=4096)
    exit_code: int | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def verify_content(self) -> Self:
        if (self.type == "TerminalOutput") != (self.data is not None) or (
            self.type == "TerminalOutput" and self.exit_code is not None
        ):
            raise ValueError("Unexpected terminal event fields")
        return self


class FencedTarget(Target):
    fence: int = Field(strict=True, ge=1, le=MAX_FENCE)


class TerminalAction(FencedTarget):
    action: Literal["attach", "open", "input", "resize", "signal", "close"]
    terminal_id: str | None = Field(default=None, pattern=r"^term-[a-f0-9]{8,32}$")
    data: str | None = Field(default=None, min_length=1, max_length=4096)
    cols: int | None = Field(default=None, strict=True, ge=20, le=300)
    rows: int | None = Field(default=None, strict=True, ge=6, le=120)

    @model_validator(mode="after")
    def verify_parameters(self) -> Self:
        if self.action == "attach":
            valid = self.terminal_id is None and self.data is None and self.cols is None and self.rows is None
        elif self.action == "open":
            valid = self.terminal_id is None and self.data is None and (self.cols is None) == (self.rows is None)
        elif self.action == "resize":
            valid = self.terminal_id is not None and self.data is None and self.cols is not None and self.rows is not None
        else:
            valid = (self.terminal_id is not None and (self.data is not None) == (self.action == "input")
                     and self.cols is None and self.rows is None)
        if not valid:
            raise ValueError("Parameters do not match the terminal action")
        return self


@dataclass(frozen=True)
class Actor:
    tenant: str
    user_id: int
    client_id: str


def target_entry(db: Session, tenant: str, target: Target, *, lock: bool = False) -> Recovery:
    ident = str(target.dev_workspace_id)
    workspace = get_workspace(db, tenant, ident, lock=lock)
    if workspace.generation != target.workspace_generation:
        raise RegistryError(409, "stale_generation")
    if workspace.archived_at is not None:
        raise RegistryError(409, "workspace_archived")
    entry = get_session(db, tenant, ident, str(target.dispatch_id))
    if entry.ref.archiveOnlyReason:
        raise RegistryError(409, entry.ref.archiveOnlyReason)
    return entry


def _lease(db: Session, tenant: str, workspace_id: str) -> WorkspaceControlLease | None:
    # All acquire/renew/action paths already serialize on the workspace row.
    # Lock this row too to linearize with the connection-disconnect cleanup.
    return db.scalar(select(WorkspaceControlLease).where(
        WorkspaceControlLease.workspace_id == tenant,
        WorkspaceControlLease.dev_workspace_id == workspace_id,
    ).with_for_update().execution_options(populate_existing=True))


def _matches(lease: WorkspaceControlLease, actor: Actor, target: Target) -> bool:
    return (lease.owner_user_id == actor.user_id and lease.client_connection_id == actor.client_id
            and lease.dispatch_id == str(target.dispatch_id) and lease.workspace_generation == target.workspace_generation)


def terminal_output_recipient(
    db: Session, tenant: str, node_id: str, node_connection: str, user_id: int, frame: TerminalReadFrame,
) -> str | None:
    """Resolve the recipient exclusively from the database; no client ID from the Node is trusted."""
    ident = str(frame.dev_workspace_id)
    # Serialize with workspace archive/generation change, then acquire/release/disconnect.
    entry = target_entry(db, tenant, frame, lock=True)
    ref = entry.ref
    if (ref.nodeId != node_id or ref.provider != frame.provider or ref.sessionId != frame.session_id
            or ref.checkoutId != str(frame.checkout_id)):
        return None
    lease = _lease(db, tenant, ident)
    if (lease is None or lease.owner_user_id != user_id or lease.node_id != node_id
            or lease.node_connection_id != node_connection or lease.node_epoch != frame.node_epoch
            or lease.checkout_id != ref.checkoutId or lease.dispatch_id != ref.dispatchId
            or lease.workspace_generation != ref.workspaceGeneration or aware_utc(lease.expires_at) <= utcnow()):
        return None
    return lease.client_connection_id


def _view(lease: WorkspaceControlLease) -> dict:
    # Client can send the monotonic fence, but only its existing authenticated
    # connection can use it. No Node connection ID or provider credential leaks.
    return {"devWorkspaceId": lease.dev_workspace_id, "dispatchId": lease.dispatch_id,
            "workspaceGeneration": lease.workspace_generation, "fence": lease.fence,
            "expiresAt": iso_utc(lease.expires_at)}


def acquire(db: Session, actor: Actor, target: Target, entry: Recovery, node_connection: str, epoch: str) -> dict:
    fresh = target_entry(db, actor.tenant, target, lock=True)
    if fresh.frame(str(target.dev_workspace_id)) != entry.frame(str(target.dev_workspace_id)):
        raise RegistryError(409, "binding_changed")
    workspace_id, at = str(target.dev_workspace_id), utcnow()
    lease = _lease(db, actor.tenant, workspace_id)
    if (lease is not None and aware_utc(lease.expires_at) > at
            and lease.workspace_generation == target.workspace_generation
            and lease.node_connection_id == node_connection and lease.node_epoch == epoch):
        if not _matches(lease, actor, target):
            raise RegistryError(409, "workspace_control_held")
        return _view(lease)
    if lease is None:
        lease = WorkspaceControlLease(workspace_id=actor.tenant, dev_workspace_id=workspace_id, fence=0)
        db.add(lease)
    if lease.fence >= MAX_FENCE:
        raise RegistryError(409, "workspace_control_fence_limit")
    lease.fence += 1
    lease.workspace_generation = target.workspace_generation
    lease.dispatch_id, lease.checkout_id, lease.node_id = fresh.ref.dispatchId, fresh.ref.checkoutId, fresh.ref.nodeId
    lease.owner_user_id, lease.client_connection_id = actor.user_id, actor.client_id
    lease.node_connection_id, lease.node_epoch = node_connection, epoch
    lease.updated_at, lease.expires_at = at, at + timedelta(seconds=LEASE_SECONDS)
    db.flush()
    return _view(lease)


def authorize(
    db: Session, actor: Actor, target: FencedTarget, node_connection: str,
    expected_epoch: str | None = None, *, extend: bool = False,
) -> tuple[Recovery, WorkspaceControlLease]:
    entry = target_entry(db, actor.tenant, target, lock=True)
    lease = _lease(db, actor.tenant, str(target.dev_workspace_id))
    now = utcnow()
    if (lease is None or lease.fence != target.fence or not _matches(lease, actor, target)
            or lease.node_id != entry.ref.nodeId or lease.checkout_id != entry.ref.checkoutId):
        raise RegistryError(409, "workspace_control_not_owned")
    if lease.node_connection_id != node_connection:
        raise RegistryError(409, "workspace_control_node_replaced")
    if expected_epoch is not None and lease.node_epoch != expected_epoch:
        raise RegistryError(409, "workspace_control_epoch_changed")
    if aware_utc(lease.expires_at) <= now:
        raise RegistryError(409, "workspace_control_expired")
    if extend:
        lease.updated_at, lease.expires_at = now, now + timedelta(seconds=LEASE_SECONDS)
        db.flush()
    return entry, lease


def renew(db: Session, actor: Actor, target: FencedTarget, node_connection: str, epoch: str) -> dict:
    _, lease = authorize(db, actor, target, node_connection, epoch, extend=True)
    return _view(lease)


def release(db: Session, actor: Actor, target: FencedTarget) -> dict:
    workspace_id = str(target.dev_workspace_id)
    get_workspace(db, actor.tenant, workspace_id, lock=True)
    lease = _lease(db, actor.tenant, workspace_id)
    if lease is None or lease.fence != target.fence or not _matches(lease, actor, target):
        raise RegistryError(409, "workspace_control_not_owned")
    now = utcnow()
    if aware_utc(lease.expires_at) > now:
        lease.updated_at = lease.expires_at = now
        db.flush()
    return _view(lease)


def disconnect(db: Session, actor: Actor) -> None:
    now = utcnow()
    db.execute(update(WorkspaceControlLease).where(
        WorkspaceControlLease.workspace_id == actor.tenant, WorkspaceControlLease.owner_user_id == actor.user_id,
        WorkspaceControlLease.client_connection_id == actor.client_id, WorkspaceControlLease.expires_at > now,
    ).values(expires_at=now, updated_at=now))
