from collections import Counter
from datetime import datetime
from graphlib import TopologicalSorter
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from .. import runtime_mode
from ..dev_workspaces.action_graph import bind_confirmed_node
from ..dev_workspaces.service import _digest, RegistryError, get_project, get_workspace, require_active_workspace
from ..models import utcnow
from ..utils.time import aware_utc
from .dispatcher import WORKTREE_REJECTIONS, lock_dispatch_visibility
from .models import OrchDispatch, OrchDispatchCommand, OrchGate, OrchRun, OrchTask
from .questions import expire_pending
from .outbox import command_for, enqueue_outbox_ready_tasks
from .schemas import DispatchReport, RunInput
from .workspace_binding import verify_binding_for_start
from .state import (
    ACTIVE_DISPATCHES, LEASED_DISPATCHES, TASK_TRANSITIONS, TERMINAL_RUNS, TERMINAL_TASKS, InvalidTransition,
    DISPATCH_OUTCOME_UNKNOWN, transition_dispatch, transition_run, transition_task,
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
    # Legacy/non-workspace orchestration keeps its historic replay semantics.
    # Bound submissions compare the entire canonical body, not just a client key.
    digest = _digest(payload) if any(t.dev_workspace_id is not None for t in payload.tasks) else None
    values = dict(create_digest=digest, id=run_id, workspace_id=workspace_id, initiator_user_id=user_id, title=payload.title,
                  client_run_key=payload.client_run_key, project_key=payload.project_key, budget_json=payload.budget,
                  status="queued", created_at=now, updated_at=now, result_json={"reason": "created"},
                  summary_json={"defaultNodeId": payload.default_node_id} if payload.default_node_id else None)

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
            if existing.create_digest is None:
                legacy_bound = db.scalar(select(OrchTask.id).where(OrchTask.workspace_id == workspace_id,
                    OrchTask.run_id == existing.id, OrchTask.dev_workspace_id.is_not(None)).limit(1))
                if legacy_bound:
                    # Old rows lack the original unmodified request; never create or silently replay one.
                    raise RegistryError(409, "legacy_run_receipt_only")
            if digest != existing.create_digest or (digest and existing.initiator_user_id != user_id):
                raise RegistryError(409, "run_idempotency_conflict")
            return existing, False
        run = inserted

    # Lock multiple development workspaces in canonical order. New and
    # replayed requests share one authoritative execution path per task.
    registered = {}
    graph_workspaces = {}
    for task in sorted(payload.tasks, key=lambda item: str(item.dev_workspace_id or "")):
        if task.dev_workspace_id is None:
            continue
        if not (runtime_mode.runtime_config.orch_outbox_enabled and runtime_mode.runtime_config.orch_dispatch_enabled):
            raise RegistryError(409, "workspace_outbox_disabled")
        dev_id = str(task.dev_workspace_id)
        workspace = get_workspace(db, workspace_id, dev_id, lock=True)
        task_payload = dict(task.payload) if isinstance(task.payload, dict) else {}
        selected_id = task_payload.get("nodeId") or payload.default_node_id or workspace.desired_node_id
        require_active_workspace(db, workspace_id, dev_id,
                                 workspace_generation=task.workspace_generation, node_id=selected_id)
        if payload.project_key is not None and get_project(db, workspace_id, workspace.project_id).repo_key != payload.project_key:
            raise RegistryError(409, "workspace_project_mismatch")
        task_payload["nodeId"] = workspace.desired_node_id
        registered[task.key] = task_payload
        if task.action_node_id:
            graph_workspaces[task.key] = workspace

    for task in payload.tasks:
        task_id = str(uuid4())
        db.add(OrchTask(
            id=task_id, workspace_id=workspace_id, run_id=run_id, task_key=task.key, title=task.title,
            depends_on_json=task.depends_on, provider=task.provider, isolation=task.isolation, base_sha=task.base_sha,
            dispatch_mode=("outbox" if task.isolation == "worktree" and runtime_mode.runtime_config.orch_outbox_enabled
                           else None),
            dev_workspace_id=str(task.dev_workspace_id) if task.dev_workspace_id else None,
            workspace_generation=task.workspace_generation,
            payload_json=registered.get(task.key, task.payload), result_json={"reason": "created"},
        ))
        if task.action_node_id:
            # Persist the referenced task first (no ORM relationships between the two modules).
            db.flush()
            bind_confirmed_node(db, workspace_id, graph_workspaces[task.key], task.graph_revision,
                                str(task.action_node_id), task, task_id, run_id)
    evaluate_run(db, run)
    enqueue_outbox_ready_tasks(db, run)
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
    return (task.status == "failed" and task.attempts < task.max_attempts
            and task.error_code not in WORKTREE_REJECTIONS | {DISPATCH_OUTCOME_UNKNOWN})


def _finish_run(db: Session, run: OrchRun, tasks: list[OrchTask], status: str, now: datetime, reason: str) -> None:
    expire_pending(db, run.workspace_id, run.id, now)
    transition_run(run, status, now, reason)
    run.summary_json = {**(run.summary_json or {}), "taskCounts": dict(Counter(task.status for task in tasks))}


def _advance_pending_task(
    task: OrchTask, by_key: dict[str, OrchTask], now: datetime, *, skip_blocked: bool = True,
) -> None:
    dependencies = [by_key[key] for key in task.depends_on_json]
    if all(dependency.status == "succeeded" for dependency in dependencies):
        transition_task(task, "ready", now, "dependencies_succeeded")
    elif skip_blocked and any(dependency.status in {"failed", "canceled", "skipped"} for dependency in dependencies):
        transition_task(task, "skipped", now, "dependency_unsuccessful")


def _has_unfinished_retries(run: OrchRun, tasks: list[OrchTask]) -> bool:
    retries = (run.result_json or {}).get("manualRetries")
    if not retries:
        return False
    unfinished = {task.id for task in tasks if task.status not in TERMINAL_TASKS}
    return any(not unfinished.isdisjoint(retry["previousTaskStatuses"]) for retry in retries)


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
            _advance_pending_task(task, by_key, now)

    failed = any(task.status == "failed" for task in tasks)
    settled = all(task.status in TERMINAL_TASKS for task in tasks)
    if run.status == "queued":
        if any(task.status == "ready" for task in tasks):
            transition_run(run, "running", now, "tasks_ready")
        elif failed or settled:
            transition_run(run, "running", now, "tasks_evaluated")
    # A retry can leave other exhausted tasks behind. Let requeued work settle
    # before closing the run on account of those failures.
    # Durable sibling attempts retain their right to report until settled,
    # even if an independent task fails first.
    owns_durable_work = any(task.dispatch_mode == "outbox" for task in tasks)
    if failed and (settled or (not owns_durable_work and not _has_unfinished_retries(run, tasks))):
        _finish_run(db, run, tasks, "failed", now, "task_failed")
    elif settled:
        _finish_run(db, run, tasks, "succeeded", now, "tasks_settled")


def retry_tasks(db: Session, run: OrchRun, user_id: int, *, task_id: str | None = None) -> list[str]:
    """Requeue failed or skipped tasks under the caller's run lock."""
    tasks = tasks_for_run(db, run)
    retryable = []
    for task in tasks:
        if task_id is not None and task.id != task_id:
            continue
        if task.status not in TASK_TRANSITIONS:
            raise InvalidTransition(f"Invalid task status for retry: {task.status}")
        if task.status in {"failed", "skipped"}:
            if task.dispatch_mode == "outbox" and task.error_code == DISPATCH_OUTCOME_UNKNOWN:
                raise InvalidTransition("Reconcile the prior dispatch before retrying its unknown outcome")
            retryable.append(task)
    if not retryable:
        return []

    previous_status = run.status
    now = utcnow()
    if run.status in TERMINAL_RUNS:
        transition_run(run, "running", now, "manual_retry")
    elif run.status != "running":
        raise InvalidTransition(f"Cannot retry tasks while run is {run.status}")

    previous_task_statuses = {task.id: task.status for task in retryable}
    by_key = {task.task_key: task for task in tasks}
    for task in retryable:
        transition_task(task, "pending", now, "manual_retry")
        _advance_pending_task(task, by_key, now, skip_blocked=False)
        task.attempts = 0
        task.result_json = None
        task.error_code = None
        task.session_id = None

    if run.summary_json and "taskCounts" in run.summary_json:
        run.summary_json = {key: value for key, value in run.summary_json.items() if key != "taskCounts"} or None
    run.updated_at = now
    audit = {
        "at": now.isoformat(),
        "userId": user_id,
        "previousRunStatus": previous_status,
        "previousTaskStatuses": previous_task_statuses,
    }
    result = run.result_json or {}
    run.result_json = {
        **result,
        "reason": "manual_retry",
        "manualRetries": [*result.get("manualRetries", []), audit],
    }
    enqueue_outbox_ready_tasks(db, run, now=now)
    return list(previous_task_statuses)


def _lock_dispatch_run(
    db: Session, workspace_id: str, node_id: str, dispatch_id: str,
) -> tuple[OrchRun | None, OrchDispatch | None]:
    """Use the aggregate lock for both initial delivery and terminal reports."""
    target = select(OrchDispatch).where(
        OrchDispatch.workspace_id == workspace_id, OrchDispatch.node_id == node_id, OrchDispatch.id == dispatch_id,
    )
    run_id = target.with_only_columns(OrchDispatch.run_id).scalar_subquery()
    parent = select(OrchRun).where(
        OrchRun.workspace_id == workspace_id, OrchRun.id == run_id,
    ).with_for_update().execution_options(populate_existing=True)
    run = db.scalar(parent)
    if run is None and db.get_bind().dialect.name == "postgresql":
        lock_dispatch_visibility(db, workspace_id, node_id, dispatch_id)
        run = db.scalar(parent)
    return run, db.scalars(target).one() if run is not None else None


def claim_dispatch_start(
    db: Session, workspace_id: str, node_id: str, dispatch_id: str, session_id: str,
    *, operation_id: str | None = None, delivery_fence: int | None = None,
) -> tuple[bool, bool, bool]:
    run, dispatch = _lock_dispatch_run(db, workspace_id, node_id, dispatch_id)
    if run is None or dispatch is None:
        return False, False, False
    if run.status != "running":
        return True, False, False
    command = command_for(db, workspace_id, dispatch_id, lock=True)
    if command is not None:
        if operation_id != dispatch.id or delivery_fence != command.delivery_fence:
            return True, False, False
        if command.state == "preparing":
            # WS acknowledged by Node, but this courier has not committed the receipt.
            return True, False, True
        if command.state != "prepared":
            return True, False, False
    elif operation_id is not None or delivery_fence is not None:
        return True, False, False
    now = utcnow()
    if (dispatch.status != "leased" or not dispatch.worktree_id or dispatch.session_id != session_id
            or dispatch.lease_expires_at is None or aware_utc(dispatch.lease_expires_at) <= aware_utc(now)):
        return True, False, False
    task = db.scalar(select(OrchTask).where(
        OrchTask.workspace_id == workspace_id, OrchTask.run_id == run.id, OrchTask.id == dispatch.task_id,
    ))
    if task is None or task.status != "dispatched" or task.session_id != session_id:
        return True, False, False
    if command is not None:
        try:
            verify_binding_for_start(db, workspace_id, node_id, dispatch_id, command.payload)
        except RegistryError:
            return True, False, False
        changed = db.execute(update(OrchDispatchCommand).where(
            OrchDispatchCommand.workspace_id == workspace_id, OrchDispatchCommand.operation_id == dispatch_id,
            OrchDispatchCommand.delivery_fence == delivery_fence, OrchDispatchCommand.state == "prepared",
        ).values(state="claimed", updated_at=now, available_at=None)
            .execution_options(synchronize_session=False)).rowcount
        if changed != 1:
            return True, False, False
    transition_dispatch(dispatch, "running", now, "delivery_claimed")
    transition_task(task, "running", now, "delivery_claimed")
    return True, True, False


def record_dispatch_report(
    db: Session, workspace_id: str, node_id: str, dispatch_id: str, report: DispatchReport,
) -> tuple[OrchRun | None, bool]:
    run, dispatch = _lock_dispatch_run(db, workspace_id, node_id, dispatch_id)
    if run is None or dispatch is None:
        return None, False
    command = command_for(db, workspace_id, dispatch_id, lock=True)
    if command is not None:
        if (run.status != "running" or command.state != "claimed" or report.operation_id != dispatch_id
                or report.delivery_fence != command.delivery_fence):
            return run, False
    elif report.operation_id is not None or report.delivery_fence is not None:
        return run, False
    if dispatch.worktree_id and (dispatch.status != "running" or dispatch.session_id != report.session_id):
        return run, False
    if dispatch.status not in LEASED_DISPATCHES:
        return run, False

    task = db.scalar(select(OrchTask).where(
        OrchTask.workspace_id == workspace_id, OrchTask.run_id == run.id, OrchTask.id == dispatch.task_id,
    ))
    if task is None or task.status not in {"dispatched", "running"}:
        return run, False

    now = utcnow()
    if dispatch.status == "leased":
        transition_dispatch(dispatch, "running", now, "execution_started")
    if task.status == "dispatched":
        transition_task(task, "running", now, "execution_started")

    result = {"summary": report.summary, "turnId": report.turn_id,
              "usage": report.usage.model_dump(by_alias=True) if report.usage else None}
    dispatch.result_json = result
    task.result_json = result
    dispatch.session_id = task.session_id = report.session_id
    task.attempts += 1
    reason = "execution_succeeded" if report.state == "succeeded" else report.error_code or "execution_failed"
    expire_pending(db, workspace_id, run.id, now, dispatch_id=dispatch_id)
    transition_dispatch(dispatch, report.state, now, reason)
    transition_task(task, report.state, now, reason)
    if command is not None:
        command.state = "finished"
        command.error_code = reason if report.state == "failed" else None
        command.updated_at = now
    evaluate_run(db, run, now=now)
    enqueue_outbox_ready_tasks(db, run, now=now)
    return run, True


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
        command = command_for(db, run.workspace_id, dispatch.id, lock=True)
        if command is not None:
            command.state, command.available_at, command.updated_at = "canceled", None, now

    _finish_run(db, run, tasks, "canceled", now, "run_canceled")
    return True
