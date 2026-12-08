"""Generation-scoped drafts. Saving a graph never enqueues an operation."""
from collections import defaultdict
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, Field, StringConstraints, model_validator
from sqlalchemy import and_, case, func, select, tuple_
from sqlalchemy.orm import Session

from ..dev_inbox.models import Ticket
from ..orch.models import OrchDispatch, OrchDispatchCommand, OrchTask
from ..utils.time import aware_utc
from .models import Checkout, DevWorkspace, WorkspaceGraph, WorkspaceGraphRun
from .schemas import Generation, _Input, _Output
from .service import RegistryError, _require_scope, get_workspace

Revision = Annotated[int, Field(strict=True, ge=0, le=2**31-1)]
Stage = Literal["draft", "accepted", "worktree_ready", "running", "succeeded", "failed", "canceled", "unknown"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
Criterion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Timestamp = Annotated[datetime, AfterValidator(aware_utc)]


class DraftNode(_Input):
    id: UUID
    title: Title
    prompt: Prompt
    acceptance_criteria: list[Criterion] = Field(default_factory=list, max_length=16)
    depends_on: list[UUID] = Field(default_factory=list, max_length=64)
    agent_provider: str | None = Field(default=None, min_length=1, max_length=20, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    model: str | None = Field(default=None, min_length=1, max_length=225)
    source_ticket_id: UUID | None = None


class GraphUpdate(_Input):
    generation: Generation
    expected_revision: Revision
    nodes: list[DraftNode] = Field(max_length=64)

    @model_validator(mode="after")
    def valid_graph(self) -> Self:
        graph = {node.id: node.depends_on for node in self.nodes}
        if len(graph) != len(self.nodes):
            raise ValueError("duplicate action node ID")
        if any(len(set(deps)) != len(deps) or set(deps)-graph.keys() for deps in graph.values()):
            raise ValueError("duplicate or missing dependency")
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise ValueError("dependencies contain a cycle") from exc
        if sum(len(n.prompt) + sum(map(len, n.acceptance_criteria)) for n in self.nodes) > 100_000:
            raise ValueError("graph exceeds text budget")
        return self


class Attempt(_Output):
    dispatch_id: UUID
    checkout_id: UUID | None
    attempt: int
    state: Stage
    started_at: Timestamp | None
    receipt_received: bool
    head_sha: str | None


class GraphNode(DraftNode):
    state: Stage = "draft"
    run_id: UUID | None = None
    task_id: UUID | None = None
    attempts: list[Attempt] = Field(default_factory=list)


class GraphOut(_Output):
    workspace_id: UUID
    generation: Generation
    revision: Revision
    nodes: list[GraphNode]


class TicketLink(_Output):
    workspace_id: UUID
    workspace_name: str
    generation: int
    action_node_id: UUID
    title: str
    run_id: UUID
    task_id: UUID
    state: Stage
    attempts: list[Attempt]


def _graph_row(db, tenant, dev_id, generation):
    return db.scalar(select(WorkspaceGraph).where(WorkspaceGraph.workspace_id == tenant,
        WorkspaceGraph.dev_workspace_id == dev_id, WorkspaceGraph.generation == generation).execution_options(populate_existing=True))


def _bindings(db, tenant, dev_id, gen):
    return db.scalars(select(WorkspaceGraphRun).where(WorkspaceGraphRun.workspace_id == tenant,
        WorkspaceGraphRun.dev_workspace_id == dev_id, WorkspaceGraphRun.generation == gen)).all()


def _attempts(db, tenant, bindings):
    """One batched, tenant-scoped lookup; never pick a checkout merely by generation."""
    by_task = {b.task_id: b for b in bindings}
    out = defaultdict(list)
    if not by_task:
        return out
    rows = db.execute(select(OrchDispatch, OrchTask, Checkout, OrchDispatchCommand)
        .join(OrchTask, and_(OrchTask.id == OrchDispatch.task_id, OrchTask.workspace_id == tenant,
                             OrchTask.run_id == OrchDispatch.run_id))
        .outerjoin(Checkout, and_(Checkout.workspace_id == tenant, Checkout.dispatch_id == OrchDispatch.id,
                                  Checkout.node_id == OrchDispatch.node_id,
                                  Checkout.dev_workspace_id == OrchTask.dev_workspace_id,
                                  Checkout.workspace_generation == OrchTask.workspace_generation))
        .outerjoin(OrchDispatchCommand, and_(OrchDispatchCommand.workspace_id == tenant,
                    OrchDispatchCommand.operation_id == OrchDispatch.id, OrchDispatchCommand.node_id == OrchDispatch.node_id))
        .where(OrchDispatch.workspace_id == tenant, OrchDispatch.task_id.in_(by_task))
        .order_by(OrchDispatch.attempt, OrchDispatch.created_at, OrchDispatch.id))
    for d, t, checkout, command in rows:
        b = by_task[t.id]
        if (b.run_id, b.dev_workspace_id, b.generation) != (d.run_id, t.dev_workspace_id, t.workspace_generation):
            continue
        exact = bool(command and checkout and isinstance(command.payload, dict)
                     and command.payload.get("dispatchId") == d.id and command.payload.get("taskId") == t.id
                     and command.payload.get("runId") == b.run_id and command.payload.get("provider") == d.provider
                     and command.payload.get("checkoutId") == checkout.id
                     and command.payload.get("devWorkspaceId") == b.dev_workspace_id
                     and command.payload.get("workspaceGeneration") == b.generation)
        receipt = bool(exact and command.state == "finished" and d.started_at and d.ended_at
                       and d.status in ("succeeded", "failed") and d.session_id
                       and "summary" in (d.result_json or {}))
        if receipt:
            stage = d.status
        elif d.status == "expired" or (command and command.state == "unknown"):
            stage = "unknown"
        elif d.status in ("failed", "canceled"):
            stage = d.status  # includes preparation failure, not necessarily a Node report
        elif exact and d.status == "running" and d.started_at:
            stage = "running"
        elif exact and checkout.state == "ready":
            stage = "worktree_ready"
        else:
            stage = "accepted" if d.status in ("queued", "leased") else "unknown"
        out[t.id].append(Attempt(dispatch_id=d.id, checkout_id=checkout.id if exact else None, attempt=d.attempt,
            state=stage, started_at=d.started_at if exact else None, receipt_received=receipt,
            head_sha=(checkout.head_sha if exact and checkout.state == "ready" and checkout.observation_seq > 1
                      and checkout.head_sha != checkout.base_sha else None)))
    return out


def read_graph(db: Session, tenant: str, dev_id: str, generation: int) -> GraphOut:
    workspace = get_workspace(db, tenant, dev_id)
    if generation < 1 or generation > workspace.generation:
        raise RegistryError(404, "workspace_generation_not_found")
    graph = _graph_row(db, tenant, dev_id, generation)
    if graph is None:
        return GraphOut(workspace_id=dev_id, generation=generation, revision=0, nodes=[])
    bindings = {b.action_node_id: b for b in _bindings(db, tenant, dev_id, generation)}
    attempts = _attempts(db, tenant, bindings.values())
    nodes = []
    for row in graph.nodes_json:
        b = bindings.get(row["id"])
        history = attempts[b.task_id] if b else []
        nodes.append(GraphNode(**row, run_id=b.run_id if b else None, task_id=b.task_id if b else None,
            state=history[-1].state if history else ("accepted" if b else "draft"), attempts=history))
    return GraphOut(workspace_id=dev_id, generation=generation, revision=graph.revision, nodes=nodes)


def save_graph(db: Session, tenant: str, dev_id: str, payload: GraphUpdate) -> GraphOut:
    workspace = get_workspace(db, tenant, dev_id, lock=True)
    if workspace.archived_at is not None:
        raise RegistryError(409, "workspace_archived")
    if workspace.generation != payload.generation:
        raise RegistryError(409, "stale_generation")
    graph = _graph_row(db, tenant, dev_id, payload.generation)
    revision = graph.revision if graph else 0
    if revision != payload.expected_revision:
        raise RegistryError(409, "graph_revision_conflict")
    docs = [node.model_dump(mode="json") for node in payload.nodes]
    proposed = {d["id"]: d for d in docs}
    previous = {d["id"]: d for d in graph.nodes_json} if graph else {}
    # Keep confirmed nodes and their provenance immutable; surrounding drafts can evolve.
    for b in _bindings(db, tenant, dev_id, payload.generation):
        if proposed.get(b.action_node_id) != previous.get(b.action_node_id):
            raise RegistryError(409, "graph_node_already_bound")
    sources = {d["source_ticket_id"] for d in docs if d["source_ticket_id"]}
    if sources:
        seen = set(db.scalars(select(Ticket.id).where(Ticket.workspace_id == tenant, Ticket.id.in_(sources))))
        if sources != seen:
            raise RegistryError(404, "ticket_not_found")
    if revision == 2**31-1:
        raise RegistryError(409, "graph_revision_limit")
    if not graph:
        graph = WorkspaceGraph(workspace_id=tenant, dev_workspace_id=dev_id, generation=payload.generation)
        db.add(graph)
    graph.revision = revision + 1
    graph.nodes_json = docs
    graph.node_count = len(docs)
    db.flush()
    return read_graph(db, tenant, dev_id, payload.generation)


def ticket_links(db: Session, tenant: str, ticket_id: str, *,
                 allowed_workspace_ids: list[str] | None = None) -> list[TicketLink]:
    _require_scope(tenant)
    query = (select(WorkspaceGraphRun, DevWorkspace.name)
        .join(DevWorkspace, and_(DevWorkspace.id == WorkspaceGraphRun.dev_workspace_id,
                                 DevWorkspace.workspace_id == tenant))
        .where(WorkspaceGraphRun.workspace_id == tenant, WorkspaceGraphRun.source_ticket_id == ticket_id))
    # Restrict rows before LIMIT or loading attempts; unrelated links cannot crowd out or leak into the page.
    if allowed_workspace_ids is not None:
        if not allowed_workspace_ids:
            return []
        query = query.where(WorkspaceGraphRun.dev_workspace_id.in_(allowed_workspace_ids))
    rows = db.execute(query.order_by(WorkspaceGraphRun.created_at.desc(), WorkspaceGraphRun.action_node_id).limit(100)).all()
    attempts = _attempts(db, tenant, (b for b, _ in rows))
    return [TicketLink(workspace_id=b.dev_workspace_id, workspace_name=name, generation=b.generation,
            action_node_id=b.action_node_id, title=b.title, run_id=b.run_id, task_id=b.task_id,
            state=attempts[b.task_id][-1].state if attempts[b.task_id] else "accepted", attempts=attempts[b.task_id])
            for b, name in rows]


def bind_confirmed_node(db, tenant, workspace, graph_revision, node_id, task_input, task_id, run_id):
    """Caller holds workspace lock, in the SAME transaction as run, task and outbox."""
    graph = _graph_row(db, tenant, workspace.id, workspace.generation)
    if graph is None or graph.revision != graph_revision:
        raise RegistryError(409, "graph_revision_conflict")
    row = next((n for n in graph.nodes_json if n["id"] == node_id), None)
    if not row:
        raise RegistryError(404, "graph_node_not_found")
    if row["depends_on"]:
        raise RegistryError(409, "graph_requires_independent_node")
    if db.get(WorkspaceGraphRun, (tenant, workspace.id, workspace.generation, node_id)):
        raise RegistryError(409, "graph_node_already_bound")
    body = task_input.payload or {}
    if (not isinstance(body, dict) or task_input.title != row["title"] or body.get("prompt") != row["prompt"]
            or (row["agent_provider"] and task_input.provider != row["agent_provider"])
            or (row["model"] and body.get("model") != row["model"])):
        raise RegistryError(409, "graph_confirmation_mismatch")
    db.add(WorkspaceGraphRun(workspace_id=tenant, dev_workspace_id=workspace.id, generation=workspace.generation,
        action_node_id=node_id, graph_revision=graph_revision, title=row["title"], source_ticket_id=row["source_ticket_id"],
        run_id=run_id, task_id=task_id))


def list_summaries(db: Session, tenant: str, workspaces: list[DevWorkspace]) -> dict:
    """Aggregate current generations only; the projection needs a fixed number of queries per page."""
    _require_scope(tenant)
    generations = [(w.id, w.generation) for w in workspaces]
    if not generations:
        return {}
    t, b, g = OrchTask, WorkspaceGraphRun, WorkspaceGraph
    partition = [t.dev_workspace_id, t.workspace_generation]
    ranked = select(
        t.id.label("task_id"), t.run_id, t.dev_workspace_id, t.workspace_generation.label("generation"), t.updated_at,
        t.status, func.count(t.id).over(partition_by=partition).label("task_count"),
        func.count(b.task_id).over(partition_by=partition).label("bound_count"),
        func.sum(case((t.status == "running", 1), else_=0)).over(partition_by=partition).label("active_count"),
        func.row_number().over(partition_by=partition, order_by=(t.updated_at.desc(), t.created_at.desc(),
                               t.id.desc())).label("position")
    ).outerjoin(b, and_(b.workspace_id == tenant, b.task_id == t.id, b.run_id == t.run_id,
                        b.dev_workspace_id == t.dev_workspace_id, b.generation == t.workspace_generation)
    ).where(t.workspace_id == tenant, tuple_(*partition).in_(generations)).subquery()
    latest = db.execute(select(ranked, g.node_count).outerjoin(g, and_(g.workspace_id == tenant,
        g.dev_workspace_id == ranked.c.dev_workspace_id, g.generation == ranked.c.generation)
    ).where(ranked.c.position == 1)).all()
    history = _attempts(db, tenant, latest)
    def stage(row):
        attempts = history[row.task_id]
        if attempts:
            return attempts[-1].state
        return {"failed":"failed", "canceled":"canceled", "skipped":"canceled"}.get(row.status, "accepted")
    return {r.dev_workspace_id: {"runId":r.run_id, "stage":stage(r), "activeNodeCount":r.active_count,
            "totalNodeCount": (r.node_count or 0) + r.task_count - r.bound_count,
            "updatedAt":aware_utc(r.updated_at)} for r in latest}
