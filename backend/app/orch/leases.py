"""Reclaim expired leases inside each workspace's transaction and RLS scope."""

import asyncio
import logging
from datetime import datetime

from anyio.to_thread import run_sync
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .. import runtime_mode
from ..fleet.hub import fleet_hub
from ..models import Workspace, utcnow
from ..tenancy import workspace_scope
from .dispatcher import dispatch_ready_tasks, ready_tasks_without_dispatch
from .models import OrchDispatch, OrchRun, OrchTask
from .outbox import command_for
from .questions import expire_pending
from .service import dispatches_for_run, evaluate_run, get_run, tasks_for_run
from .state import DISPATCH_OUTCOME_UNKNOWN, LEASED_DISPATCHES, LEASE_EXPIRED, TERMINAL_RUNS
from .state import transition_dispatch, transition_task


logger = logging.getLogger(__name__)
LEASE_SWEEP_SECONDS = 30


def _reclaim_workspace(db: Session, workspace_id: str, now: datetime) -> tuple[int, list[str]]:
    expired = (OrchDispatch.status.in_(LEASED_DISPATCHES), OrchDispatch.lease_expires_at < now)
    expired_in_run = select(OrchDispatch.id).where(
        OrchDispatch.workspace_id == workspace_id, OrchDispatch.run_id == OrchRun.id, *expired,
    ).exists()

    # All aggregate writers lock the run before its children. Workers skip runs
    # already being updated by a sweep or cancellation in another transaction.
    runs = db.scalars(select(OrchRun).where(
        OrchRun.workspace_id == workspace_id, expired_in_run,
    ).order_by(OrchRun.id).with_for_update(skip_locked=True)).all()

    reclaimed = 0
    ready_runs = []
    for run in runs:
        dispatches = db.scalars(dispatches_for_run(run).where(*expired).order_by(
            OrchDispatch.attempt.desc(), OrchDispatch.id,
        ).with_for_update(skip_locked=True)).all()
        if not dispatches:
            continue
        tasks = {task.id: task for task in tasks_for_run(db, run)}
        readied_task = False
        for dispatch in dispatches:
            # An isolated prompt with an accepted delivery claim might still be
            # running on its host. Do not start a new attempt automatically.
            command = command_for(db, workspace_id, dispatch.id, lock=True)
            uncertain = command is not None or (dispatch.worktree_id is not None and dispatch.status == "running")
            if command is not None:
                command.state, command.available_at, command.updated_at = "unknown", None, now
                command.error_code = DISPATCH_OUTCOME_UNKNOWN
            reason = DISPATCH_OUTCOME_UNKNOWN if uncertain else LEASE_EXPIRED
            expire_pending(db, workspace_id, run.id, now, dispatch_id=dispatch.id)
            transition_dispatch(dispatch, "expired", now, reason)
            reclaimed += 1
            task = tasks.get(dispatch.task_id)
            if run.status in TERMINAL_RUNS or task is None or task.status not in {"dispatched", "running"}:
                continue
            task.attempts += 1
            transition_task(task, "failed", now, reason)
            if not uncertain and task.attempts < task.max_attempts:
                transition_task(task, "ready", now, LEASE_EXPIRED)
                readied_task = True

        evaluate_run(db, run, now=now)
        if readied_task and run.status == "running":
            ready_runs.append(run.id)
    return reclaimed, ready_runs


def _workspace_ids(sessions: sessionmaker[Session]) -> list[str]:
    with sessions() as db:
        return list(db.scalars(select(Workspace.id).order_by(Workspace.id)))


def _reclaim_expired_leases(sessions: sessionmaker[Session], now: datetime) -> tuple[int, list[tuple[str, str]]]:
    reclaimed = 0
    ready_runs = []
    for workspace_id in _workspace_ids(sessions):
        # Start a fresh transaction after setting the scope so the Session hook
        # applies it even for a PostgreSQL role subject to FORCE RLS.
        with workspace_scope(workspace_id), sessions.begin() as db:
            count, run_ids = _reclaim_workspace(db, workspace_id, now)
            reclaimed += count
            ready_runs.extend((workspace_id, run_id) for run_id in run_ids)
    return reclaimed, ready_runs


def reclaim_expired_leases(sessions: sessionmaker[Session], *, now: datetime | None = None) -> int:
    reclaimed, _ = _reclaim_expired_leases(sessions, now or utcnow())
    return reclaimed


def _scan_ready_runs(sessions: sessionmaker[Session]) -> list[tuple[str, str]]:
    runs = []
    for workspace_id in _workspace_ids(sessions):
        with workspace_scope(workspace_id), sessions() as db:
            eligible = ready_tasks_without_dispatch(workspace_id).where(OrchTask.run_id == OrchRun.id).exists()
            run_ids = db.scalars(select(OrchRun.id).where(
                OrchRun.workspace_id == workspace_id, OrchRun.status == "running", eligible,
            ).order_by(OrchRun.id))
            runs.extend((workspace_id, run_id) for run_id in run_ids)
    return runs


async def _dispatch_runs(
    sessions: sessionmaker[Session], runs: list[tuple[str, str]], *, hub, now: datetime | None,
) -> None:
    for workspace_id, run_id in runs:
        try:
            with workspace_scope(workspace_id), sessions() as db:
                run = await run_sync(get_run, db, workspace_id, run_id)
                if run is not None:
                    await dispatch_ready_tasks(db, run, hub=hub, now=now)
                    await asyncio.to_thread(db.commit)
        except Exception:
            logger.exception("Failed to dispatch ready tasks for orchestration run %s", run_id)


async def sweep_leases(sessions: sessionmaker[Session], *, hub, now: datetime | None = None) -> None:
    _, reclaimed_runs = await run_sync(_reclaim_expired_leases, sessions, now or utcnow())
    if runtime_mode.runtime_config.orch_dispatch_enabled:
        await _dispatch_runs(sessions, reclaimed_runs, hub=hub, now=now)
        eligible = await run_sync(_scan_ready_runs, sessions)
        attempted = set(reclaimed_runs)
        await _dispatch_runs(sessions, [run for run in eligible if run not in attempted], hub=hub, now=now)


async def run_lease_reaper(sessions: sessionmaker[Session], stop: asyncio.Event, *, hub=fleet_hub) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=LEASE_SWEEP_SECONDS)
            return
        except TimeoutError:
            pass
        try:
            await sweep_leases(sessions, hub=hub)
        except Exception:
            logger.exception("Failed to sweep orchestration leases and ready tasks")
