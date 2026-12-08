from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import runtime_mode
from ..database import get_db
from ..models import AgentNode, User
from ..fleet.execution_hosts import RouteProvider
from ..fleet.hub import fleet_hub
from ..runtime_mode import require_core_mode
from ..security import current_user, node_from_token
from ..tenancy import apply_workspace_scope, workspace_scope
from ..workspaces import get_personal_workspace
from . import action_graph as graphs, plan_drafts as planner, service, session_recovery as recovery
from .control_plane import ClaimInput, workspace_control
from .schemas import (
    ArchiveInput, CheckoutList, CheckoutOut, ExecutionHostList, ExecutionHostOut, ProjectInput, ProjectList, ProjectOut,
    LatestRunSummary, RenewInput, WorkspaceInput, WorkspaceList, WorkspaceOut,
)


router = APIRouter(prefix="/api/v1/fleet/dev", tags=["development-workspaces"], dependencies=[Depends(require_core_mode)])


@contextmanager
def _tenant(db: Session, user: User) -> Iterator[str]:
    workspace_id = get_personal_workspace(db, user).id
    with workspace_scope(workspace_id):
        # As in Fleet orchestration, user auth may have already opened the transaction.
        apply_workspace_scope(db.connection())
        try:
            yield workspace_id
        except service.RegistryError as exc:
            raise HTTPException(exc.status_code, detail=exc.code) from exc


@router.post("/projects", response_model=ProjectOut, status_code=201, responses={200: {"model": ProjectOut}})
def create_project(
    payload: ProjectInput, response: Response, user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        project, created = service.create_project(db, tenant, payload)
        result = ProjectOut.model_validate(project)
        if not created:
            response.status_code = 200
        db.commit()
        return result


@router.get("/projects", response_model=ProjectList)
def list_projects(
    cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        rows, next_cursor = service.list_projects(db, tenant, cursor=str(cursor) if cursor else None, limit=limit)
        return ProjectList(items=[ProjectOut.model_validate(row) for row in rows], next_cursor=next_cursor)


@router.get("/projects/{project_id}", response_model=ProjectOut)
def read_project(project_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        return ProjectOut.model_validate(service.get_project(db, tenant, str(project_id)))


@router.get("/projects/{project_id}/execution-hosts", response_model=ExecutionHostList)
async def list_execution_hosts(
    project_id: UUID, response: Response, provider: RouteProvider,
    node_id: UUID | None = Query(None, alias="nodeId"), cursor: UUID | None = None,
    limit: int = Query(50, ge=1, le=100), user: User = Depends(current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"

    def registrations():
        try:
            with _tenant(db, user) as tenant:
                rows, next_cursor = service.list_execution_hosts(
                    db, tenant, str(project_id), node_id=str(node_id) if node_id else None,
                    cursor=str(cursor) if cursor else None, limit=limit,
                )
                return tenant, rows, next_cursor
        finally:
            db.close()

    tenant, rows, next_cursor = await run_in_threadpool(registrations)
    live = await fleet_hub.workspace_route_snapshot(tenant, [row["node_id"] for row in rows], provider)
    return ExecutionHostList(items=[
        ExecutionHostOut(**row, provider=provider, state=live[row["node_id"]][0], missing_capabilities=live[row["node_id"]][1])
        for row in rows
    ], next_cursor=next_cursor)


@router.post("/workspaces", response_model=WorkspaceOut, status_code=201, responses={200: {"model": WorkspaceOut}})
def create_workspace(
    payload: WorkspaceInput, response: Response, user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        workspace, created = service.create_workspace(db, tenant, payload)
        result = WorkspaceOut.model_validate(workspace)
        if not created:
            response.status_code = 200
        db.commit()
        return result


@router.get("/workspaces", response_model=WorkspaceList)
def list_workspaces(
    project_id: UUID | None = Query(None, alias="projectId"), include_archived: bool = Query(False, alias="includeArchived"),
    cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        rows, next_cursor = service.list_workspaces(
            db, tenant, project_id=str(project_id) if project_id else None, include_archived=include_archived,
            cursor=str(cursor) if cursor else None, limit=limit,
        )
        summaries = graphs.list_summaries(db, tenant, rows)
        return WorkspaceList(items=[WorkspaceOut.model_validate(row).model_copy(update={
            "latest_run_summary": LatestRunSummary.model_validate(summaries[row.id]) if row.id in summaries else None,
        }) for row in rows], next_cursor=next_cursor)


@router.get("/workspaces/{dev_workspace_id}", response_model=WorkspaceOut)
def read_workspace(dev_workspace_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        return WorkspaceOut.model_validate(service.get_workspace(db, tenant, str(dev_workspace_id)))


@router.get("/workspaces/{dev_workspace_id}/graph", response_model=graphs.GraphOut)
def read_workspace_graph(dev_workspace_id: UUID, response: Response, generation: int = Query(ge=1, le=2**31-1),
                         user: User = Depends(current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    with _tenant(db, user) as tenant:
        return graphs.read_graph(db, tenant, str(dev_workspace_id), generation)


@router.put("/workspaces/{dev_workspace_id}/graph", response_model=graphs.GraphOut)
def save_workspace_graph(dev_workspace_id: UUID, payload: graphs.GraphUpdate, response: Response,
                         user: User = Depends(current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    with _tenant(db, user) as tenant:
        result = graphs.save_graph(db, tenant, str(dev_workspace_id), payload)
        db.commit()
        return result


@router.post("/workspaces/{dev_workspace_id}/plan-drafts", response_model=planner.Draft)
async def draft_workspace_plan(
    dev_workspace_id: UUID, payload: planner.Goal, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"

    def resolve():
        try:
            with _tenant(db, user) as tenant:
                return planner.binding(db, tenant, str(dev_workspace_id))
        finally:
            db.close()  # Never hold a transaction during model inference.

    try:
        target = await run_in_threadpool(resolve)
        goal = planner.sanitize_goal(payload.goal)
        with planner.single_flight(target):
            connection = await fleet_hub.get_online_node(target.tenant, target.node_id)
            allowed = planner.candidates(connection)
            reply = await fleet_hub.call_node_rpc(target.tenant, target.node_id, {
                "type": "workspace.plan_draft", "provider": "hermes", "goal": goal, "candidates": allowed,
            }, expected_connection=connection, expected_result_type="WorkspacePlanDraftResult",
                required_capability=planner.CAPABILITY, timeout=planner.TIMEOUT_SECONDS)
            if await run_in_threadpool(resolve) != target:
                raise service.RegistryError(409, "workspace_changed")
            if await fleet_hub.get_online_node(target.tenant, target.node_id) is not connection:
                raise service.RegistryError(503, "planner_unavailable")
            # Heartbeat reports can change even on the same authenticated connection.
            current = planner.candidates(connection)
            return planner.parse_reply(reply, [item for item in allowed if item in current])
    except service.RegistryError as exc:
        raise HTTPException(exc.status_code, detail=exc.code) from exc


@router.get("/workspaces/{dev_workspace_id}/checkouts", response_model=CheckoutList)
def list_checkouts(
    dev_workspace_id: UUID, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100),
    dispatch_id: UUID | None = Query(None, alias="dispatchId"),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        workspace, rows, next_cursor = service.list_checkouts(
            db, tenant, str(dev_workspace_id), cursor=str(cursor) if cursor else None, limit=limit,
            dispatch_id=str(dispatch_id) if dispatch_id else None,
        )
        items = [CheckoutOut.model_validate(row).model_copy(update={
            "is_current": workspace.archived_at is None and row.workspace_generation == workspace.generation,
        }) for row in rows]
        return CheckoutList(items=items, next_cursor=next_cursor)

@router.get("/workspaces/{dev_workspace_id}/sessions", response_model=recovery.SessionList)
def list_workspace_sessions(
    dev_workspace_id: UUID, response: Response, cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    with _tenant(db, user) as tenant:
        return recovery.list_sessions(db, tenant, str(dev_workspace_id), str(cursor) if cursor else None, limit)


@router.get("/workspaces/{dev_workspace_id}/sessions/{dispatch_id}", response_model=recovery.SessionRef)
def read_workspace_session_ref(
    dev_workspace_id: UUID, dispatch_id: UUID, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    with _tenant(db, user) as tenant:
        return recovery.get_session(db, tenant, str(dev_workspace_id), str(dispatch_id)).ref


@router.post("/workspaces/{dev_workspace_id}/sessions/{dispatch_id}/read", response_model=recovery.SessionReadOut)
async def read_workspace_session(
    dev_workspace_id: UUID, dispatch_id: UUID, payload: recovery.SessionReadInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    workspace_id, attempt_id = str(dev_workspace_id), str(dispatch_id)

    def resolve(reason: str | None = None, reply: dict | None = None, original: dict | None = None):
        # Begin a fresh scope after the network wait. Do not keep a transaction,
        # registry lock or expired ORM instances across the WebSocket request.
        with _tenant(db, user) as tenant:
            entry = recovery.get_session(db, tenant, workspace_id, attempt_id)
            if entry.ref.workspaceGeneration != payload.workspace_generation:
                raise HTTPException(409, detail="workspace_generation_mismatch")
            if entry.ref.archiveOnlyReason or payload.source == "archive" or reason is not None:
                return recovery.archive(db, tenant, entry, reason)
            frame = entry.frame(workspace_id)
            if reply is None:
                return tenant, entry.ref.nodeId, frame
            if frame != original:
                return recovery.archive(db, tenant, entry, "binding_changed")
            return recovery.node_snapshot(entry.ref, frame, reply) or recovery.archive(
                db, tenant, entry, "node_snapshot_unavailable",
            )

    try:
        resolved = await run_in_threadpool(resolve)
    finally:
        await run_in_threadpool(db.close)
    if isinstance(resolved, recovery.SessionReadOut):
        return resolved
    tenant, node_id, frame = resolved
    connection = await fleet_hub.get_online_node(tenant, node_id)
    if connection is None:
        return await run_in_threadpool(resolve, "node_offline")
    reply = await fleet_hub.call_node_rpc(tenant, node_id, frame, timeout=5, expected_connection=connection)
    if await fleet_hub.get_online_node(tenant, node_id) is not connection:
        return await run_in_threadpool(resolve, "node_connection_changed")
    if reply.get("code") == "node_offline":
        return await run_in_threadpool(resolve, "node_offline")
    verified = await run_in_threadpool(resolve, None, reply, frame)
    if verified.source == "node" and await fleet_hub.get_online_node(tenant, node_id) is not connection:
        await run_in_threadpool(db.close)
        return await run_in_threadpool(resolve, "node_connection_changed")
    return verified


@router.post("/workspaces/{dev_workspace_id}/archive", response_model=WorkspaceOut)
def archive_workspace(
    dev_workspace_id: UUID, payload: ArchiveInput, user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        workspace = service.archive_workspace(db, tenant, str(dev_workspace_id), payload.expected_generation)
        result = WorkspaceOut.model_validate(workspace)
        db.commit()
        return result


@router.post("/workspaces/{dev_workspace_id}/renew", response_model=WorkspaceOut)
def renew_workspace(
    dev_workspace_id: UUID, payload: RenewInput, user: User = Depends(current_user), db: Session = Depends(get_db),
):
    with _tenant(db, user) as tenant:
        workspace = service.renew_workspace(db, tenant, str(dev_workspace_id), payload)
        result = WorkspaceOut.model_validate(workspace)
        db.commit()
        return result


@router.post("/internal/terminal-permits/{operation_id}/claim")
async def claim_workspace_terminal_input(
    operation_id: UUID, payload: ClaimInput, response: Response,
    node: AgentNode = Depends(node_from_token), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    if not runtime_mode.runtime_config.workspace_control_enabled:
        raise HTTPException(409, detail="workspace_control_disabled")
    tenant, node_id = node.workspace_id, node.id
    # End token lookup before awaiting socket state or checking the lease.
    await run_in_threadpool(db.close)

    @contextmanager
    def current_db():
        yield db

    try:
        return await workspace_control.claim(current_db, tenant, node_id, str(operation_id), payload)
    except service.RegistryError as exc:
        raise HTTPException(exc.status_code, detail=exc.code) from exc
