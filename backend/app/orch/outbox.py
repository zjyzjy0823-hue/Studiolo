"""Durable V2 orchestration admission and a post-commit, fenced courier."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from .. import runtime_mode
from ..dev_workspaces.service import RegistryError
from ..fleet.hub import fleet_hub
from ..models import Workspace, utcnow
from ..tenancy import workspace_scope
from .dispatcher import LEASE_SECONDS, OPENCODE_MODEL_ID, PROVIDERS, WORKTREE_REJECTIONS, _worktree_receipt
from .models import OrchDispatch, OrchDispatchCommand, OrchRun, OrchTask
from .state import ACTIVE_DISPATCHES, DISPATCH_OUTCOME_UNKNOWN, transition_dispatch, transition_task
from .workspace_binding import record_binding_receipt, reserve_binding, verify_binding_for_start


CAPABILITY = "orch.dispatch.v2"
COURIER_TTL = 45
COURIER_RPC_SECONDS = 30
REDELIVERY_SECONDS = 3
MAX_BATCH = 8
DUE_STATES = {"submitted", "preparing", "unknown"}
AMBIGUOUS = {"rpc_timeout", "node_disconnected", "rpc_error", "dispatch_preparing"}
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CourierTicket:
    workspace_id: str
    operation_id: str
    node_id: str
    fence: int
    payload: dict[str, Any]
    previously_unconfirmed: bool
    route_error: str | None = None


def command_for(db: Session, workspace_id: str, dispatch_id: str, *, lock: bool = False) -> OrchDispatchCommand | None:
    statement = select(OrchDispatchCommand).where(
        OrchDispatchCommand.workspace_id == workspace_id, OrchDispatchCommand.operation_id == dispatch_id,
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return db.scalar(statement)


def _set(command: OrchDispatchCommand, state: str, at: datetime, error: str | None = None,
         available_at: datetime | None = None) -> None:
    command.state, command.error_code = state, error
    command.updated_at, command.available_at = at, available_at


def enqueue_outbox_ready_tasks(db: Session, run: OrchRun, *, now: datetime | None = None) -> None:
    """Admit under the caller's run write lock. This function cannot access Fleet."""
    # Work is committed even when the courier is administratively paused;
    # dispatch_due_commands enforces the global transmission switch.
    if run.status != "running":
        return
    db.flush()
    workspace = run.workspace_id
    active = select(OrchDispatch.id).where(
        OrchDispatch.workspace_id == workspace, OrchDispatch.run_id == run.id, OrchDispatch.task_id == OrchTask.id,
        OrchDispatch.status.in_(ACTIVE_DISPATCHES),
    ).exists()
    tasks = db.scalars(select(OrchTask).where(
        OrchTask.workspace_id == workspace, OrchTask.run_id == run.id, OrchTask.status == "ready",
        OrchTask.dispatch_mode == "outbox", ~active,
    ).order_by(OrchTask.created_at, OrchTask.id)).all()
    at = now or utcnow()
    has_rejection = False
    for task in tasks:
        payload = task.payload_json if isinstance(task.payload_json, dict) else {}
        node_id = payload.get("nodeId") or (run.summary_json or {}).get("defaultNodeId")
        if not isinstance(node_id, str) or not 1 <= len(node_id) <= 36:
            continue
        provider = task.provider or ""
        prompt, cwd = payload.get("prompt"), payload.get("cwd")
        model = payload.get("model") if provider == "opencode" else None
        operation = str(uuid4())
        dispatch = OrchDispatch(id=operation, workspace_id=workspace, run_id=run.id, task_id=task.id,
                                attempt=task.attempts + 1, node_id=node_id, provider=provider, status="queued",
                                created_at=at, updated_at=at)
        db.add(dispatch)
        command = OrchDispatchCommand(
            operation_id=operation, workspace_id=workspace, node_id=node_id,
            payload={
                "type": "orch.dispatch", "requestId": operation, "dispatchId": operation,
                "runId": run.id, "taskId": task.id, "attempt": dispatch.attempt,
                "taskKey": task.task_key, "taskTitle": task.title, "provider": provider,
                "prompt": prompt if isinstance(prompt, str) and prompt.strip() else task.title,
                "cwd": cwd if isinstance(cwd, str) else None, "isolation": "worktree",
                "leaseSeconds": LEASE_SECONDS,
                **({"baseSha": task.base_sha} if task.base_sha else {}),
                **({"model": model} if isinstance(model, str) else {}),
            }, state="submitted", delivery_fence=0, available_at=at, created_at=at, updated_at=at,
        )
        db.add(command)
        reason = None
        if provider not in PROVIDERS or task.isolation != "worktree":
            reason = "isolation_unsupported"
        elif not isinstance(cwd, str) or not cwd.strip():
            reason = "worktree_required_cwd"
        elif model is not None and (not isinstance(model, str) or not OPENCODE_MODEL_ID.fullmatch(model)):
            reason = "invalid_isolated_model"
        if reason is None and task.dev_workspace_id is not None:
            try:
                binding = reserve_binding(
                    db, workspace, task.dev_workspace_id, task.workspace_generation, node_id, operation,
                    project_key=run.project_key, requested_base_sha=task.base_sha,
                )
            except RegistryError as error:
                reason = error.code
            else:
                command.payload = {**command.payload, **binding}
        if reason:
            _reject(command, dispatch, task, at, reason)
            has_rejection = True
    if has_rejection:
        from .service import evaluate_run
        evaluate_run(db, run, now=at)
    else:
        db.flush()


def _workspace_ids(sessions: sessionmaker[Session]) -> list[str]:
    with sessions() as db:
        return list(db.scalars(select(Workspace.id).order_by(Workspace.id)))


def _claim_due(sessions: sessionmaker[Session], workspace: str, now: datetime) -> CourierTicket | None:
    with workspace_scope(workspace), sessions.begin() as db:
        runnable = select(OrchDispatch.id).join(OrchRun, OrchRun.id == OrchDispatch.run_id).where(
            OrchDispatch.id == OrchDispatchCommand.operation_id,
            OrchDispatch.workspace_id == workspace, OrchRun.workspace_id == workspace,
            OrchDispatch.status == "queued", OrchRun.status == "running",
        ).exists()
        command = db.scalar(select(OrchDispatchCommand).where(
            OrchDispatchCommand.workspace_id == workspace, OrchDispatchCommand.state.in_(DUE_STATES),
            OrchDispatchCommand.available_at <= now, runnable,
        ).order_by(OrchDispatchCommand.available_at, OrchDispatchCommand.operation_id).limit(1)
            .with_for_update(skip_locked=True))
        if command is None:
            return None
        old_fence = command.delivery_fence
        fence = old_fence + 1
        # Compare-and-swap is defense in depth for non-PostgreSQL test setups.
        count = db.execute(update(OrchDispatchCommand).where(
            OrchDispatchCommand.workspace_id == workspace, OrchDispatchCommand.operation_id == command.operation_id,
            OrchDispatchCommand.delivery_fence == old_fence, OrchDispatchCommand.state.in_(DUE_STATES),
        ).values(state="preparing", delivery_fence=fence,
                 available_at=now + timedelta(seconds=COURIER_TTL), updated_at=now)
            .execution_options(synchronize_session=False)).rowcount
        if count != 1:
            return None
        # Enqueue-time eligibility is not a grant to prepare files indefinitely.
        # A registration can be revoked, or its workspace archived/renewed while queued offline.
        route_error = None
        if "checkoutId" in command.payload:
            try:
                verify_binding_for_start(db, workspace, command.node_id, command.operation_id,
                                         command.payload, require_ready=False)
            except RegistryError as exc:
                route_error = exc.code
        return CourierTicket(workspace, command.operation_id, command.node_id, fence, dict(command.payload),
                             previously_unconfirmed=command.state in {"preparing", "unknown"}, route_error=route_error)


def _reject(command, dispatch, task, at, reason):
    _set(command, "rejected", at, reason)
    transition_dispatch(dispatch, "failed", at, reason)
    # Explicit preparation/configuration rejections need an operator change.
    task.attempts += 1
    task_reason = reason if reason in WORKTREE_REJECTIONS else "outbox_delivery_rejected"
    transition_task(task, "failed", at, task_reason)


def _park(command, dispatch, task, at, reason):
    _set(command, "unknown", at, reason)
    transition_dispatch(dispatch, "expired", at, DISPATCH_OUTCOME_UNKNOWN)
    task.attempts += 1
    transition_task(task, "failed", at, DISPATCH_OUTCOME_UNKNOWN)


def _record_delivery(sessions: sessionmaker[Session], ticket: CourierTicket, reply: dict, at: datetime) -> None:
    from .service import _lock_dispatch_run, evaluate_run

    with workspace_scope(ticket.workspace_id), sessions.begin() as db:
        run, dispatch = _lock_dispatch_run(db, ticket.workspace_id, ticket.node_id, ticket.operation_id)
        if run is None or dispatch is None or run.status != "running" or dispatch.status != "queued":
            return
        command = command_for(db, ticket.workspace_id, ticket.operation_id, lock=True)
        if command is None or command.delivery_fence != ticket.fence or command.state != "preparing":
            return  # stale courier; authoritative state belongs to a later fence
        task = db.scalar(select(OrchTask).where(
            OrchTask.id == dispatch.task_id, OrchTask.workspace_id == ticket.workspace_id,
        ))
        if task is None or task.status != "ready" or task.dispatch_mode != "outbox":
            return
        if reply.get("ok") is not True:
            code = reply.get("code")
            reason = code if isinstance(code, str) and 1 <= len(code) <= 64 else "rejected"
            if reason == "node_offline" and not ticket.previously_unconfirmed:
                _set(command, "submitted", at, reason, at + timedelta(seconds=REDELIVERY_SECONDS))
            elif reason in AMBIGUOUS or reason == "node_offline":
                _set(command, "unknown", at, reason, at + timedelta(seconds=REDELIVERY_SECONDS))
            elif reason == "dispatch_recovery_required" or (ticket.previously_unconfirmed and (
                ticket.route_error is not None or reason in {"host_provider_not_ready", "host_capability_missing"}
            )):
                # Current host readiness cannot disprove an earlier, unconfirmed delivery.
                _park(command, dispatch, task, at, reason)
                evaluate_run(db, run, now=at)
            else:
                _reject(command, dispatch, task, at, reason)
                evaluate_run(db, run, now=at)
            return

        receipt = _worktree_receipt(reply, dispatch, task)
        sid = reply.get("sessionId")
        if (reply.get("operationId") != ticket.operation_id or type(reply.get("deliveryFence")) is not int
                or reply.get("deliveryFence") != ticket.fence or receipt is None
                or not isinstance(sid, str) or not sid.strip() or len(sid) > 255):
            _reject(command, dispatch, task, at, "invalid_worktree_receipt")
            evaluate_run(db, run, now=at)
            return
        if reply.get("nodeState") == "delivery_claimed":
            # This Core has no grant in its durable state. Treat contradictory
            # Node observations as evidence to reconcile, not authorization.
            _park(command, dispatch, task, at, "node_claim_unmatched")
            evaluate_run(db, run, now=at)
            return
        if reply.get("nodeState") != "prepared":
            _reject(command, dispatch, task, at, "invalid_worktree_receipt")
            evaluate_run(db, run, now=at)
            return

        try:
            record_binding_receipt(db, ticket.workspace_id, ticket.node_id, ticket.operation_id,
                                   command.payload, reply, receipt)
        except RegistryError as error:
            # If epoch changed before the Core receipt commit, no start was authorized.
            _reject(command, dispatch, task, at, error.code)
            evaluate_run(db, run, now=at)
            return

        dispatch.cwd, dispatch.worktree_path = receipt.cwd, receipt.worktree_path
        dispatch.worktree_id, dispatch.base_sha = receipt.worktree_id, receipt.base_sha
        dispatch.session_id = task.session_id = sid
        transition_dispatch(dispatch, "leased", at, "worktree_prepared")
        dispatch.lease_expires_at = at + timedelta(seconds=LEASE_SECONDS)
        transition_task(task, "dispatched", at, "worktree_prepared")
        _set(command, "prepared", at)


async def dispatch_due_commands(sessions: sessionmaker[Session], *, hub=fleet_hub,
                                now: datetime | None = None) -> int:
    """All sender awaits occur after claim COMMIT and before receipt BEGIN."""
    if not runtime_mode.runtime_config.orch_dispatch_enabled:
        return 0

    bind = sessions.kw.get("bind")
    serialize_receipts = (asyncio.Lock() if bind is not None and bind.dialect.name == "sqlite" else None)

    async def deliver(ticket: CourierTicket) -> None:
        try:
            with workspace_scope(ticket.workspace_id):
                reply = {"ok": False, "code": ticket.route_error} if ticket.route_error else await hub.call_node_rpc(
                    ticket.workspace_id, ticket.node_id, {
                        **ticket.payload, "operationId": ticket.operation_id, "deliveryFence": ticket.fence,
                    }, timeout=COURIER_RPC_SECONDS, required_capability=CAPABILITY,
                )
        except Exception:
            logger.warning("Orchestration courier request failed")
            reply = {"ok": False, "code": "rpc_error"}
        if serialize_receipts is not None:
            # In-memory SQLite fixtures share one connection; keep the receipt
            # writes serial without serializing the network calls.
            async with serialize_receipts:
                await asyncio.to_thread(_record_delivery, sessions, ticket, reply, now or utcnow())
        else:
            await asyncio.to_thread(_record_delivery, sessions, ticket, reply, now or utcnow())

    tickets = []
    for workspace in await asyncio.to_thread(_workspace_ids, sessions):
        while len(tickets) < MAX_BATCH:
            ticket = await asyncio.to_thread(_claim_due, sessions, workspace, now or utcnow())
            if ticket is None:
                break
            tickets.append(ticket)
        if len(tickets) == MAX_BATCH:
            break
    await asyncio.gather(*(deliver(ticket) for ticket in tickets))
    return len(tickets)


async def run_dispatch_worker(sessions: sessionmaker[Session], stop: asyncio.Event, *, hub=fleet_hub) -> None:
    while not stop.is_set():
        try:
            await dispatch_due_commands(sessions, hub=hub)
        except Exception:
            logger.exception("Orchestration outbox scan failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.6)
        except TimeoutError:
            continue
