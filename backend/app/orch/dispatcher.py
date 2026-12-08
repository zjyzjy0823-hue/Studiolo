"""Lease ready tasks to their explicitly assigned nodes."""

import asyncio
from datetime import datetime, timedelta
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from anyio.to_thread import run_sync
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..models import utcnow
from ..tenancy import apply_workspace_scope, workspace_scope
from .models import OrchDispatch, OrchRun, OrchTask
from .schemas import WorktreeReceipt
from .state import ACTIVE_DISPATCHES, transition_dispatch, transition_task


PROVIDERS = {"codex", "opencode", "hermes", "antigravity", "openclaw"}
LEASE_SECONDS = 600
WORKTREE_V1 = "orch.worktree.v1"
OPENCODE_MODEL_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.:+/-]{1,160}")
UNCERTAIN_ACK = {"rpc_timeout", "node_disconnected", "node_offline", "dispatch_preparing"}
WORKTREE_REJECTIONS = {
    "invalid_worktree_receipt", "isolation_unsupported", "worktree_required_cwd",
    "worktree_prepare_failed", "dispatch_conflict", "dispatch_recovery_required", "unsupported_isolation",
    "invalid_isolated_model", "opencode_model_unavailable", "outbox_delivery_rejected",
    "workspace_repo_mismatch", "workspace_repo_unverified", "workspace_base_unpinned",
    "workspace_archived", "stale_generation", "base_mismatch", "workspace_receipt_mismatch",
    "workspace_binding_invalid", "workspace_node_mismatch", "workspace_not_found",
    "dispatch_checkout_conflict", "physical_checkout_already_bound", "host_provider_not_ready", "host_capability_missing",
    "node_not_found",
}


def _dispatches_for_task(task: OrchTask):
    return select(OrchDispatch).where(
        OrchDispatch.workspace_id == task.workspace_id, OrchDispatch.run_id == task.run_id,
        OrchDispatch.task_id == task.id,
    )


def _worktree_receipt(reply: dict, dispatch: OrchDispatch, task: OrchTask) -> WorktreeReceipt | None:
    try:
        receipt = WorktreeReceipt.model_validate({
            k: reply.get(k) for k in ("cwd", "worktreePath", "worktreeId", "baseSha")
        })
    except ValidationError:
        return None
    if receipt.worktree_id != dispatch.id or (task.base_sha and receipt.base_sha != task.base_sha):
        return None
    return receipt


def _reject_dispatch(dispatch: OrchDispatch, task: OrchTask, at: datetime, reason: str) -> None:
    transition_dispatch(dispatch, "failed", at, reason)
    if reason in WORKTREE_REJECTIONS:
        # These need a configuration/input change or explicit recovery. Don't
        # accumulate failed attempts and worktrees on each 30-second sweep.
        task.attempts += 1
        transition_task(task, "failed", at, reason)


def ready_tasks_without_dispatch(workspace_id: str):
    active = select(OrchDispatch.id).where(
        OrchDispatch.workspace_id == workspace_id,
        OrchDispatch.run_id == OrchTask.run_id,
        OrchDispatch.task_id == OrchTask.id,
        OrchDispatch.status.in_(ACTIVE_DISPATCHES),
        # A queued isolated RPC with a lost acknowledgement must be redelivered
        # under the same ID, not be replaced by a second attempt.
        (OrchDispatch.status != "queued") | (OrchTask.isolation != "worktree"),
    ).exists()
    return select(OrchTask).where(
        OrchTask.workspace_id == workspace_id, OrchTask.status == "ready", ~active,
        (OrchTask.dispatch_mode.is_(None)) | (OrchTask.dispatch_mode != "outbox"),
    )


def lock_dispatch_visibility(db: Session, workspace_id: str, node_id: str, dispatch_id: str) -> None:
    # An HTTP report can arrive before the transaction that sent its RPC commits.
    # The reporting transaction can wait for that insert even across Core workers.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": f"{workspace_id}:{node_id}:{dispatch_id}"})


def _lock_ready_tasks(db: Session, workspace_id: str, run_id: str) -> tuple[OrchRun | None, list[OrchTask]]:
    apply_workspace_scope(db.connection())
    db.flush()
    run = db.scalar(select(OrchRun).where(
        OrchRun.workspace_id == workspace_id, OrchRun.id == run_id, OrchRun.status == "running",
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if run is None:
        return None, []

    tasks = list(db.scalars(ready_tasks_without_dispatch(workspace_id).where(
        OrchTask.run_id == run.id,
    ).order_by(OrchTask.created_at, OrchTask.id).execution_options(populate_existing=True)))
    return run, tasks


def _prepare_rpc(db: Session, dispatch: OrchDispatch) -> None:
    lock_dispatch_visibility(db, dispatch.workspace_id, dispatch.node_id, dispatch.id)
    db.flush()


async def dispatch_ready_tasks(db: Session, run: OrchRun, *, hub, now: datetime | None = None) -> list[str]:
    """Return newly leased IDs. The caller owns the transaction and its commit."""
    if not runtime_mode.runtime_config.orch_dispatch_enabled:
        return []

    workspace_id, run_id = run.workspace_id, run.id
    postgres = db.get_bind().dialect.name == "postgresql"
    leased = []
    with workspace_scope(workspace_id):
        if postgres:
            run, tasks = await run_sync(_lock_ready_tasks, db, workspace_id, run_id)
        else:
            run, tasks = _lock_ready_tasks(db, workspace_id, run_id)
        if run is None:
            return []

        default_node_id = (run.summary_json or {}).get("defaultNodeId")
        for task in tasks:
            payload = task.payload_json if isinstance(task.payload_json, dict) else {}
            node_id = payload.get("nodeId") or default_node_id
            if not isinstance(node_id, str) or not 1 <= len(node_id) <= 36:
                continue

            provider = task.provider or ""
            if provider in PROVIDERS and await hub.get_online_node(workspace_id, node_id) is None:
                continue

            at = now or utcnow()
            required = task.isolation == "worktree"
            previous = _dispatches_for_task(task)
            dispatch = db.scalar(previous.where(OrchDispatch.status == "queued")) if required else None
            if dispatch is None:
                # The insert/WS reply share a transaction. A rollback before
                # commit still retries an isolated attempt under the same ID.
                index = db.scalar(select(func.count()).select_from(previous.subquery())) if required else None
                dispatch_id = str(uuid5(NAMESPACE_URL, f"studiolo:orch:{task.id}:{index}")) if required else str(uuid4())
                dispatch = OrchDispatch(
                    id=dispatch_id, workspace_id=workspace_id, run_id=run_id, task_id=task.id,
                    attempt=task.attempts + 1, node_id=node_id, provider=provider, status="queued",
                    created_at=at, updated_at=at,
                )
                db.add(dispatch)
            if provider not in PROVIDERS:
                reason = "isolation_unsupported" if required else "unsupported_provider"
                _reject_dispatch(dispatch, task, at, reason)
                continue

            if task.isolation not in {"worktree", "shared"}:
                _reject_dispatch(dispatch, task, at, "unsupported_isolation")
                continue
            prompt, cwd = payload.get("prompt"), payload.get("cwd")
            model = payload.get("model") if provider == "opencode" else None
            if model is not None and (
                not required or not isinstance(model, str) or not OPENCODE_MODEL_ID.fullmatch(model)
            ):
                _reject_dispatch(dispatch, task, at, "invalid_isolated_model")
                continue
            if required and (not isinstance(cwd, str) or not cwd.strip()):
                _reject_dispatch(dispatch, task, at, "worktree_required_cwd")
                continue

            if postgres:
                # Reports can wait for this transaction in the AnyIO worker pool.
                await asyncio.to_thread(_prepare_rpc, db, dispatch)
            else:
                db.flush()
            reply = await hub.call_node_rpc(workspace_id, node_id, {
                "type": "orch.dispatch", "requestId": dispatch.id,
                "runId": run_id, "taskId": task.id, "dispatchId": dispatch.id, "attempt": dispatch.attempt,
                "taskKey": task.task_key, "taskTitle": task.title,
                "provider": provider, "prompt": prompt if isinstance(prompt, str) else task.title,
                "cwd": cwd if isinstance(cwd, str) else None, "leaseSeconds": LEASE_SECONDS,
                **({"isolation": "worktree"} if required else {}),
                **({"baseSha": task.base_sha} if task.base_sha else {}),
                **({"model": model} if model is not None else {}),
            }, timeout=30, **({"required_capability": WORKTREE_V1} if required else {}))

            at = now or utcnow()
            session_id = reply.get("sessionId")
            if reply.get("ok") is not True or not isinstance(session_id, str) or not 1 <= len(session_id) <= 255:
                code = reply.get("code")
                reason = code if isinstance(code, str) and 1 <= len(code) <= 64 else "rejected"
                if required and reason in UNCERTAIN_ACK:
                    dispatch.updated_at = at
                    dispatch.result_json = {"reason": "dispatch_ack_unknown", "rpcCode": reason}
                else:
                    _reject_dispatch(dispatch, task, at, reason)
                continue
            if required:
                receipt = _worktree_receipt(reply, dispatch, task)
                if receipt is None:
                    _reject_dispatch(dispatch, task, at, "invalid_worktree_receipt")
                    continue
                dispatch.cwd = receipt.cwd
                dispatch.worktree_id = receipt.worktree_id
                dispatch.worktree_path = receipt.worktree_path
                dispatch.base_sha = receipt.base_sha

            transition_dispatch(dispatch, "leased", at, "lease_acquired")
            dispatch.lease_expires_at = at + timedelta(seconds=LEASE_SECONDS)
            dispatch.session_id = task.session_id = session_id
            transition_task(task, "dispatched", at, "dispatch_leased")
            leased.append(dispatch.id)

        def settle():
            if any(task.status == "failed" for task in tasks):
                from .service import evaluate_run
                evaluate_run(db, run, now=now)
            else:
                db.flush()

        if postgres:
            await asyncio.to_thread(settle)
        else:
            settle()
    return leased
