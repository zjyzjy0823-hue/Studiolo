"""Project the legacy Core Agent task receipt without changing the scheduler or performing a write."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Agent, AgentTask, AutomationActionReceipt, AutomationExecution, AutomationWorkflow
from ..utils.time import iso_utc

Phase = Literal["unverified", "queued", "claimed", "completed", "failed"]


class AgentTaskReceipt(TypedDict):
    phase: Phase
    taskId: str | None
    createdAt: str | None
    claimedAt: str | None
    finishedAt: str | None


@dataclass(frozen=True)
class TaskEvidence:
    id: str
    agent_id: str
    status: str
    created_at: datetime
    claimed_at: datetime | None
    completed_at: datetime | None


def _state(task: TaskEvidence | None) -> AgentTaskReceipt:
    phase: Phase = "unverified"
    if task is not None:
        if task.status == "queued" and task.claimed_at is None and task.completed_at is None:
            phase = "queued"
        elif task.status == "running" and task.claimed_at is not None and task.completed_at is None:
            # The legacy claim endpoint also sets status=running. It proves uptake,
            # not that a provider or model received a prompt or began executing.
            phase = "claimed"
        elif task.status in ("completed", "failed") and task.claimed_at is not None and task.completed_at is not None:
            phase = "completed" if task.status == "completed" else "failed"
    return {
        "phase": phase,
        "taskId": task.id if task else None,
        "createdAt": iso_utc(task.created_at) if task else None,
        "claimedAt": iso_utc(task.claimed_at) if task else None,
        "finishedAt": iso_utc(task.completed_at) if task and phase in ("completed", "failed") else None,
    }


def agent_task_receipts(db: Session, workflow: AutomationWorkflow, executions: list[AutomationExecution]) -> dict[str, AgentTaskReceipt]:
    """Read at most two batched queries per 200 matching executions.

    Only internal durable receipts are authority for links; historical result JSON,
    task titles, timestamps and incoming completion notifications are not.
    """
    agent_by_execution = {}
    for item in executions:
        action = item.action_snapshot
        if (item.workflow_id != workflow.id or item.workspace_id != workflow.workspace_id
                or item.trigger_type == "simulation" or not isinstance(action, dict) or action.get("type") != "agent.run"):
            continue
        config = action.get("config")
        agent_by_execution[item.id] = config.get("agent_id") if isinstance(config, dict) else None

    projected = {ident: _state(None) for ident in agent_by_execution}
    ids = list(agent_by_execution)
    for start in range(0, len(ids), 200):
        receipts = db.scalars(select(AutomationActionReceipt).where(
            AutomationActionReceipt.execution_id.in_(ids[start:start + 200]),
            AutomationActionReceipt.status == "succeeded",
            AutomationActionReceipt.action_key == "0",
        ))
        task_by_execution = {}
        for receipt in receipts:
            summary = receipt.result_summary
            task = summary.get("taskId") if isinstance(summary, dict) else None
            agent = agent_by_execution[receipt.execution_id]
            if isinstance(task, str) and 0 < len(task) <= 36 and isinstance(agent, str):
                task_by_execution[receipt.execution_id] = (task, agent)
        if not task_by_execution:
            continue
        # Select metadata only. Do not load prompts, raw provider results, or error text.
        evidence = db.execute(select(
            AgentTask.id, AgentTask.agent_id, AgentTask.status, AgentTask.created_at,
            AgentTask.claimed_at, AgentTask.completed_at,
        ).join(Agent, Agent.id == AgentTask.agent_id).where(
            Agent.user_id == workflow.user_id,
            Agent.workspace_id == workflow.workspace_id,
            AgentTask.id.in_({task for task, _ in task_by_execution.values()}),
        ))
        tasks = {(row.id, row.agent_id): TaskEvidence(*row) for row in evidence}
        for ident, binding in task_by_execution.items():
            projected[ident] = _state(tasks.get(binding))

    return projected
