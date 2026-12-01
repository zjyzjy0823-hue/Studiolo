"""Reclaim expired leases inside each workspace's transaction and RLS scope."""

import asyncio
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..models import Workspace, utcnow
from ..tenancy import workspace_scope
from .models import OrchDispatch, OrchRun
from .service import dispatches_for_run, evaluate_run, tasks_for_run
from .state import LEASED_DISPATCHES, LEASE_EXPIRED, TERMINAL_RUNS, transition_dispatch, transition_task


logger = logging.getLogger(__name__)
LEASE_SWEEP_SECONDS = 30


def _reclaim_workspace(db: Session, workspace_id: str, now: datetime) -> int:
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
    for run in runs:
        dispatches = db.scalars(dispatches_for_run(run).where(*expired).order_by(
            OrchDispatch.attempt.desc(), OrchDispatch.id,
        ).with_for_update(skip_locked=True)).all()
        if not dispatches:
            continue
        tasks = {task.id: task for task in tasks_for_run(db, run)}
        for dispatch in dispatches:
            transition_dispatch(dispatch, "expired", now, LEASE_EXPIRED)
            reclaimed += 1
            task = tasks.get(dispatch.task_id)
            if run.status in TERMINAL_RUNS or task is None or task.status not in {"dispatched", "running"}:
                continue
            task.attempts += 1
            transition_task(task, "failed", now, LEASE_EXPIRED)
            if task.attempts < task.max_attempts:
                transition_task(task, "ready", now, LEASE_EXPIRED)

        evaluate_run(db, run, now=now)
    return reclaimed


def reclaim_expired_leases(sessions: sessionmaker[Session], *, now: datetime | None = None) -> int:
    now = now or utcnow()
    with sessions() as db:
        workspace_ids = db.scalars(select(Workspace.id).order_by(Workspace.id)).all()

    reclaimed = 0
    for workspace_id in workspace_ids:
        # Start a fresh transaction after setting the scope so the Session hook
        # applies it even for a PostgreSQL role subject to FORCE RLS.
        with workspace_scope(workspace_id), sessions.begin() as db:
            reclaimed += _reclaim_workspace(db, workspace_id, now)
    return reclaimed


async def run_lease_reaper(sessions: sessionmaker[Session], stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=LEASE_SWEEP_SECONDS)
            return
        except TimeoutError:
            pass
        try:
            await asyncio.to_thread(reclaim_expired_leases, sessions)
        except Exception:
            logger.exception("Failed to reclaim expired orchestration leases")
