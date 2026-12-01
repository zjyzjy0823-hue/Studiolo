"""Lease ready tasks to their explicitly assigned nodes."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

from anyio.to_thread import run_sync
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..models import utcnow
from ..tenancy import apply_workspace_scope, workspace_scope
from .models import OrchDispatch, OrchRun, OrchTask
from .state import ACTIVE_DISPATCHES, transition_dispatch, transition_task


PROVIDERS = {"codex", "opencode", "hermes", "antigravity", "openclaw"}
LEASE_SECONDS = 600


def ready_tasks_without_dispatch(workspace_id: str):
    active = select(OrchDispatch.id).where(
        OrchDispatch.workspace_id == workspace_id,
        OrchDispatch.run_id == OrchTask.run_id,
        OrchDispatch.task_id == OrchTask.id,
        OrchDispatch.status.in_(ACTIVE_DISPATCHES),
    ).exists()
    return select(OrchTask).where(
        OrchTask.workspace_id == workspace_id, OrchTask.status == "ready", ~active,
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
            dispatch = OrchDispatch(
                id=str(uuid4()), workspace_id=workspace_id, run_id=run_id, task_id=task.id,
                attempt=task.attempts + 1, node_id=node_id, provider=provider, status="queued",
                created_at=at, updated_at=at,
            )
            db.add(dispatch)
            if provider not in PROVIDERS:
                transition_dispatch(dispatch, "failed", at, "unsupported_provider")
                continue

            if postgres:
                # Reports can wait for this transaction in the AnyIO worker pool.
                await asyncio.to_thread(_prepare_rpc, db, dispatch)
            else:
                db.flush()
            prompt, cwd = payload.get("prompt"), payload.get("cwd")
            reply = await hub.call_node_rpc(workspace_id, node_id, {
                "type": "orch.dispatch", "requestId": dispatch.id,
                "runId": run_id, "taskId": task.id, "dispatchId": dispatch.id, "attempt": dispatch.attempt,
                "taskKey": task.task_key, "taskTitle": task.title,
                "provider": provider, "prompt": prompt if isinstance(prompt, str) else task.title,
                "cwd": cwd if isinstance(cwd, str) else None, "leaseSeconds": LEASE_SECONDS,
            }, timeout=30)

            at = now or utcnow()
            session_id = reply.get("sessionId")
            if reply.get("ok") is not True or not isinstance(session_id, str) or not 1 <= len(session_id) <= 255:
                code = reply.get("code")
                reason = code if isinstance(code, str) and 1 <= len(code) <= 64 else "rejected"
                transition_dispatch(dispatch, "failed", at, reason)
                continue

            transition_dispatch(dispatch, "leased", at, "lease_acquired")
            dispatch.lease_expires_at = at + timedelta(seconds=LEASE_SECONDS)
            dispatch.session_id = task.session_id = session_id
            transition_task(task, "dispatched", at, "dispatch_leased")
            leased.append(dispatch.id)

        if postgres:
            await asyncio.to_thread(db.flush)
        else:
            db.flush()
    return leased
