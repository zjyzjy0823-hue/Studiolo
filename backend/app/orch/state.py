"""Allowed orchestration transitions and the metadata written with each change."""

from datetime import datetime

from .models import OrchDispatch, OrchGate, OrchRun, OrchTask


RUN_TRANSITIONS = {
    "queued": {"running", "canceled"},
    "running": {"succeeded", "failed", "canceled"},
    "succeeded": {"running"},
    "failed": {"running"},
    "canceled": {"running"},
}
TASK_TRANSITIONS = {
    "pending": {"ready", "skipped", "canceled"},
    "ready": {"dispatched", "canceled"},
    "dispatched": {"running", "failed", "canceled"},  # A lease can expire before execution starts.
    "running": {"succeeded", "failed", "canceled"},
    "failed": {"pending", "ready"},
    "succeeded": set(),
    "skipped": {"pending"},
    "canceled": set(),
}
DISPATCH_TRANSITIONS = {
    "queued": {"leased", "failed", "canceled"},
    "leased": {"running", "expired", "canceled"},
    "running": {"succeeded", "failed", "expired", "canceled"},
    "succeeded": set(),
    "failed": set(),
    "expired": set(),
    "canceled": set(),
}
GATE_TRANSITIONS = {
    "pending": {"approved", "denied", "expired"},
    "approved": set(),
    "denied": set(),
    "expired": set(),
}

TERMINAL_RUNS = {"succeeded", "failed", "canceled"}
TERMINAL_TASKS = {"succeeded", "failed", "skipped", "canceled"}
ACTIVE_DISPATCHES = {"queued", "leased", "running"}
LEASED_DISPATCHES = {"leased", "running"}
LEASE_EXPIRED = "lease_expired"


class InvalidTransition(ValueError):
    pass


def _transition(item, allowed: dict[str, set[str]], status: str, at: datetime, reason: str) -> None:
    if status not in allowed.get(item.status, ()):
        raise InvalidTransition(f"Invalid {type(item).__name__} transition: {item.status} -> {status}")
    item.status = status
    item.updated_at = at
    item.result_json = {**(item.result_json or {}), "reason": reason}


def transition_run(run: OrchRun, status: str, at: datetime, reason: str) -> None:
    _transition(run, RUN_TRANSITIONS, status, at, reason)
    run.finished_at = at if status in TERMINAL_RUNS else None


def transition_task(task: OrchTask, status: str, at: datetime, reason: str) -> None:
    if task.status == "failed" and status == "ready" and task.attempts >= task.max_attempts:
        raise InvalidTransition("Task has exhausted its attempts")
    if task.status == "dispatched" and status == "failed" and reason != LEASE_EXPIRED:
        raise InvalidTransition("A dispatched task can fail before running only on lease expiry")
    _transition(task, TASK_TRANSITIONS, status, at, reason)
    if status in TERMINAL_TASKS:
        task.finished_at = at
    elif status in {"pending", "ready"}:
        task.finished_at = None
    if status == "failed":
        task.error_code = reason
    elif status in {"dispatched", "succeeded", "canceled"}:
        task.error_code = None


def transition_dispatch(dispatch: OrchDispatch, status: str, at: datetime, reason: str) -> None:
    _transition(dispatch, DISPATCH_TRANSITIONS, status, at, reason)
    if status == "running":
        dispatch.started_at = at
    if status not in ACTIVE_DISPATCHES:
        dispatch.ended_at = at
    if status in {"failed", "expired"}:
        dispatch.error_code = reason


def transition_gate(gate: OrchGate, status: str, at: datetime, reason: str) -> None:
    _transition(gate, GATE_TRANSITIONS, status, at, reason)
    gate.decided_at = at
