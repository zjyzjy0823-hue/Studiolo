"""Translate a durable dispatch's workspace intent into tenant-checked registry evidence."""

import re
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..dev_workspaces.models import Checkout
from ..dev_workspaces.schemas import CheckoutObservation
from ..dev_workspaces.service import (
    RegistryError, bind_checkout, get_project, record_checkout, require_active_workspace,
)
from .schemas import WorktreeReceipt


_REPO_KEY = re.compile(r"git:[0-9a-f]{64}")
BINDING_FIELDS = ("devWorkspaceId", "workspaceGeneration", "checkoutId", "workspaceRepoKey")


def reserve_binding(
    db: Session, tenant: str, dev_workspace_id: str, generation: int, node_id: str,
    dispatch_id: str, *, project_key: str | None, requested_base_sha: str | None,
) -> dict[str, Any]:
    # Check configuration before creating a checkout row. Core records intent;
    # Node must independently corroborate the repoKey from its local Git source.
    workspace = require_active_workspace(
        db, tenant, dev_workspace_id, workspace_generation=generation, node_id=node_id,
    )
    configured_key = get_project(db, tenant, workspace.project_id).repo_key
    if project_key is not None and configured_key != project_key:
        raise RegistryError(409, "workspace_project_mismatch")
    if not _REPO_KEY.fullmatch(configured_key):
        raise RegistryError(409, "workspace_repo_unverified")
    if workspace.desired_base_sha is None:
        raise RegistryError(409, "workspace_base_unpinned")
    checkout = bind_checkout(
        db, tenant, dev_workspace_id, workspace_generation=generation, node_id=node_id,
        dispatch_id=dispatch_id, requested_base_sha=requested_base_sha,
    )
    return {
        "devWorkspaceId": dev_workspace_id,
        "workspaceGeneration": generation,
        "checkoutId": checkout.id,
        "workspaceRepoKey": configured_key,
        "baseSha": checkout.desired_base_sha,
    }


def verify_binding_for_start(
    db: Session, tenant: str, node_id: str, dispatch_id: str, payload: dict, *, require_ready: bool = True,
) -> None:
    if "checkoutId" not in payload:
        return
    require_active_workspace(db, tenant, payload["devWorkspaceId"],
                             workspace_generation=payload["workspaceGeneration"], node_id=node_id)
    checkout = db.scalar(select(Checkout).where(
        Checkout.workspace_id == tenant, Checkout.id == payload["checkoutId"],
        Checkout.dev_workspace_id == payload["devWorkspaceId"], Checkout.dispatch_id == dispatch_id,
        Checkout.node_id == node_id, Checkout.workspace_generation == payload["workspaceGeneration"],
    ).execution_options(populate_existing=True))
    if checkout is None:
        raise RegistryError(409, "dispatch_checkout_conflict")
    if require_ready and checkout.state != "ready":
        raise RegistryError(409, "checkout_not_ready")


def record_binding_receipt(
    db: Session, tenant: str, node_id: str, dispatch_id: str, payload: dict, reply: dict,
    receipt: WorktreeReceipt,
) -> None:
    if "checkoutId" not in payload:
        return
    if any(type(reply.get(key)) is not type(payload[key]) or reply[key] != payload[key] for key in BINDING_FIELDS):
        raise RegistryError(409, "workspace_receipt_mismatch")
    verify_binding_for_start(db, tenant, node_id, dispatch_id, payload, require_ready=False)
    try:
        observation = CheckoutObservation(
            workspace_generation=payload["workspaceGeneration"], observation_seq=1, state="ready",
            worktree_id=receipt.worktree_id, worktree_path=receipt.worktree_path,
            cwd=receipt.cwd, base_sha=receipt.base_sha, head_sha=receipt.base_sha,
        )
    except ValidationError as exc:
        raise RegistryError(409, "workspace_receipt_mismatch") from exc
    record_checkout(db, tenant, payload["checkoutId"], node_id=node_id, observation=observation)
