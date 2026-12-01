from collections import Counter
from datetime import datetime
from graphlib import TopologicalSorter
from uuid import uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from ..models import utcnow
from .models import OrchDispatch, OrchGate, OrchRun, OrchTask
from .schemas import RunInput
from .state import (
    ACTIVE_DISPATCHES, TERMINAL_RUNS, TERMINAL_TASKS,
    transition_dispatch, transition_run, transition_task,
)


def get_run(db: Session, workspace_id: str, run_id: str, *, lock: bool = False) -> OrchRun | None:
    query = select(OrchRun).where(OrchRun.workspace_id == workspace_id, OrchRun.id == run_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalar(query)


def _run_by_client_key(db: Session, workspace_id: str, client_run_key: str) -> OrchRun | None:
    return db.scalar(select(OrchRun).where(
        OrchRun.workspace_id == workspace_id, OrchRun.client_run_key == client_run_key,
    ))


def create_run(db: Session, workspace_id: str, user_id: int, payload: RunInput) -> tuple[OrchRun, bool]:
    run_id = str(uuid4())
    now = utcnow()
    values = dict(id=run_id, workspace_id=workspace_id, initiator_user_id=user_id, title=payload.title,
                  client_run_key=payload.client_run_key, project_key=payload.project_key, budget_json=payload.budget,
                  status="queued", created_at=now, updated_at=now, result_json={"reason": "created"})

    if payload.client_run_key is None:
        run = OrchRun(**values)
        db.add(run)
        db.flush()
    else:
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        inserted = db.scalar(insert(OrchRun).values(**values).on_conflict_do_nothing(
            index_elements=[OrchRun.workspace_id, OrchRun.client_run_key],
        ).returning(OrchRun))
        if inserted is None:
            # The unique constraint serializes concurrent requests with the same key.
            existing = _run_by_client_key(db, workspace_id, payload.client_run_key)
            assert existing is not None
            return existing, False
        run = inserted

    for task in payload.tasks:
        db.add(OrchTask(
            id=str(uuid4()), workspace_id=workspace_id, run_id=run_id, task_key=task.key, title=task.title,
            depends_on_json=task.depends_on, provider=task.provider, isolation=task.isolation,
            payload_json=task.payload, result_json={"reason": "created"},
        ))
    evaluate_run(db, run)
    return run, True


def list_runs(
    db: Session, workspace_id: str, status: str | None, limit: int, after: OrchRun | None,
) -> tuple[list[OrchRun], str | None]:
    query = select(OrchRun).where(OrchRun.workspace_id == workspace_id)
    if status is not None:
        query = query.where(OrchRun.status == status)
    if after is not None:
        query = query.where(or_(
            OrchRun.created_at < after.created_at,
            and_(OrchRun.created_at == after.created_at, OrchRun.id < after.id),
        ))
    runs = list(db.scalars(query.order_by(OrchRun.created_at.desc(), OrchRun.id.desc()).limit(limit + 1)))
    return runs[:limit], runs[limit - 1].id if len(runs) > limit else None


def tasks_for_run(db: Session, run: OrchRun) -> list[OrchTask]:
    return list(db.scalars(select(OrchTask).where(
        OrchTask.workspace_id == run.workspace_id, OrchTask.run_id == run.id,
    ).order_by(OrchTask.created_at, OrchTask.id)))


def dispatches_for_run(run: OrchRun) -> Select[tuple[OrchDispatch]]:
    return select(OrchDispatch).where(OrchDispatch.workspace_id == run.workspace_id, OrchDispatch.run_id == run.id)


def gates_for_run(run: OrchRun) -> Select[tuple[OrchGate]]:
    return select(OrchGate).where(OrchGate.workspace_id == run.workspace_id, OrchGate.run_id == run.id)


def _can_retry(task: OrchTask) -> bool:
    return task.status == "failed" and task.attempts < task.max_attempts


def _finish_run(run: OrchRun, tasks: list[OrchTask], status: str, now: datetime, reason: str) -> None:
    transition_run(run, status, now, reason)
    run.summary_json = {"taskCounts": dict(Counter(task.status for task in tasks))}


def evaluate_run(db: Session, run: OrchRun, *, now: datetime | None = None) -> None:
    """Settle task readiness and the run outcome. The caller owns the run's write lock."""
    if run.status in TERMINAL_RUNS:
        return

    db.flush()
    now = now or utcnow()
    tasks = tasks_for_run(db, run)
    by_key = {task.task_key: task for task in tasks}
    graph = TopologicalSorter({task.task_key: task.depends_on_json for task in tasks})
    for key in graph.static_order():
        task = by_key[key]
        if _can_retry(task):
            transition_task(task, "ready", now, "retry_available")
        elif task.status == "pending":
            dependencies = [by_key[key] for key in task.depends_on_json]
            if all(dependency.status == "succeeded" for dependency in dependencies):
                transition_task(task, "ready", now, "dependencies_succeeded")
            elif any(dependency.status in {"failed", "canceled", "skipped"} for dependency in dependencies):
                transition_task(task, "skipped", now, "dependency_unsuccessful")

    failed = any(task.status == "failed" for task in tasks)
    settled = all(task.status in TERMINAL_TASKS for task in tasks)
    if run.status == "queued":
        if any(task.status == "ready" for task in tasks):
            transition_run(run, "running", now, "tasks_ready")
        elif failed or settled:
            transition_run(run, "running", now, "tasks_evaluated")
    if failed:
        _finish_run(run, tasks, "failed", now, "task_failed")
    elif settled:
        _finish_run(run, tasks, "succeeded", now, "tasks_settled")


def cancel_run(db: Session, run: OrchRun) -> bool:
    """Cancel the run and its open work under the caller's run lock."""
    if run.status in TERMINAL_RUNS:
        return False

    now = utcnow()
    tasks = tasks_for_run(db, run)
    for task in tasks:
        if _can_retry(task):
            transition_task(task, "ready", now, "retry_available")
        if task.status not in TERMINAL_TASKS:
            transition_task(task, "canceled", now, "run_canceled")
    for dispatch in db.scalars(dispatches_for_run(run).where(
        OrchDispatch.status.in_(ACTIVE_DISPATCHES),
    ).with_for_update()):
        transition_dispatch(dispatch, "canceled", now, "run_canceled")

    _finish_run(run, tasks, "canceled", now, "run_canceled")
    return True
