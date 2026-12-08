import asyncio
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..dev_workspaces.service import RegistryError
from ..fleet.hub import fleet_hub
from ..models import AgentNode, User, utcnow
from ..runtime_mode import require_core_mode
from ..security import current_user, node_from_token
from ..tenancy import apply_workspace_scope, workspace_scope
from ..workspaces import get_personal_workspace
from . import questions, service
from .dispatcher import dispatch_ready_tasks
from .models import OrchDispatch, OrchDispatchCommand, OrchGate, OrchRun, OrchTask
from .schemas import (
    CancelRunResult, DispatchOut, DispatchReport, DispatchStart, GateDecision, GateOut, RetryResult, RunInput, RunList, RunOut,
    RunStatus, RunTree, TaskOut, WorkerAnswer, WorkerAsk, WorkerQuestionProof,
)
from .state import InvalidTransition, transition_gate


router = APIRouter(prefix="/api/v1/fleet/orch", tags=["orchestration"], dependencies=[Depends(require_core_mode)])
report_router = APIRouter(prefix="/api/v1/orch", tags=["orchestration"], dependencies=[Depends(require_core_mode)])


@contextmanager
def _workspace_session(db: Session, user: User) -> Iterator[str]:
    workspace_id = get_personal_workspace(db, user).id
    with workspace_scope(workspace_id):
        # JWT authentication already opened the transaction.
        apply_workspace_scope(db.connection())
        yield workspace_id


def _create_run(db: Session, user: User, payload: RunInput) -> tuple[OrchRun, bool, RunOut]:
    with _workspace_session(db, user) as workspace_id:
        try:
            run, created = service.create_run(db, workspace_id, user.id, payload)
        except RegistryError as error:
            raise HTTPException(error.status_code, detail={"code": error.code}) from error
        if created:
            db.commit()
        return run, created, RunOut.model_validate(run)


@router.post("/runs", response_model=RunOut, status_code=201, responses={200: {"model": RunOut}})
async def create_run(payload: RunInput, response: Response, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    run, created, result = await run_in_threadpool(_create_run, db, user, payload)
    if created:
        await dispatch_ready_tasks(db, run, hub=fleet_hub)
        await asyncio.to_thread(db.commit)
    else:
        response.status_code = 200
    return result


def _record_report(db: Session, node: AgentNode, dispatch_id: str, payload: DispatchReport) -> tuple[OrchRun, bool]:
    with workspace_scope(node.workspace_id):
        apply_workspace_scope(db.connection())
        run, changed = service.record_dispatch_report(db, node.workspace_id, node.id, dispatch_id, payload)
        if run is None:
            raise HTTPException(404, "Dispatch not found")
        if changed:
            db.commit()
        return run, changed


@report_router.post("/dispatches/{dispatch_id}/start")
def start_dispatch(dispatch_id: str, payload: DispatchStart, node: AgentNode = Depends(node_from_token),
                   db: Session = Depends(get_db)) -> dict[str, bool]:
    with workspace_scope(node.workspace_id):
        apply_workspace_scope(db.connection())
        exists, started, pending = service.claim_dispatch_start(
            db, node.workspace_id, node.id, dispatch_id, payload.session_id,
            operation_id=payload.operation_id, delivery_fence=payload.delivery_fence,
        )
        if not exists:
            raise HTTPException(404, "Dispatch not found")
        if started:
            db.commit()
    return {"started": started, **({"pending": True} if pending else {})}


@report_router.post("/dispatches/{dispatch_id}/report")
async def report_dispatch(dispatch_id: str, payload: DispatchReport, node: AgentNode = Depends(node_from_token),
                          db: Session = Depends(get_db)) -> dict[str, bool]:
    run, changed = await run_in_threadpool(_record_report, db, node, dispatch_id, payload)
    if changed:
        await dispatch_ready_tasks(db, run, hub=fleet_hub)
        await asyncio.to_thread(db.commit)
    return {"changed": changed}


@router.get("/runs", response_model=RunList)
def list_runs(status: RunStatus | None = None, limit: int = Query(default=50, ge=1, le=100),
              cursor: str | None = Query(default=None, max_length=36),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        after = None
        if cursor is not None:
            after = service.get_run(db, workspace_id, cursor)
            if after is None:
                raise HTTPException(422, "Invalid run cursor")
        runs, next_cursor = service.list_runs(db, workspace_id, status, limit, after)
        return RunList(items=[RunOut.model_validate(run) for run in runs], next_cursor=next_cursor)


@router.get("/runs/{run_id}", response_model=RunTree)
def get_run(run_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        run = service.get_run(db, workspace_id, run_id)
        if run is None:
            raise HTTPException(404, "Run not found")

        dispatches: dict[str, list[DispatchOut]] = defaultdict(list)
        for dispatch in db.scalars(service.dispatches_for_run(run).order_by(OrchDispatch.attempt, OrchDispatch.id)):
            dispatches[dispatch.task_id].append(DispatchOut.model_validate(dispatch))

        if command_ids := [dispatch.id for group in dispatches.values() for dispatch in group]:
            commands = db.scalars(select(OrchDispatchCommand).where(
                OrchDispatchCommand.workspace_id == workspace_id, OrchDispatchCommand.operation_id.in_(command_ids),
            ))
            selected = {command.operation_id: command for command in commands}
            for group in dispatches.values():
                for dispatch in group:
                    if command := selected.get(dispatch.id):
                        dispatch.operation_id = command.operation_id
                        dispatch.delivery_fence = command.delivery_fence
                        dispatch.delivery_state = command.state
                        dispatch.delivery_error_code = command.error_code
                        dispatch.checkout_id = command.payload.get("checkoutId")
        tasks = []
        for task in service.tasks_for_run(db, run):
            task_out = TaskOut.model_validate(task)
            task_out.dispatches = dispatches[task.id]
            tasks.append(task_out)

        gates = db.scalars(service.gates_for_run(run).order_by(OrchGate.created_at, OrchGate.id))
        return RunTree(run=RunOut.model_validate(run), tasks=tasks,
                       gates=[GateOut.model_validate(gate) for gate in gates])


@router.post("/runs/{run_id}/cancel", response_model=CancelRunResult)
def cancel_run(run_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        run = service.get_run(db, workspace_id, run_id, lock=True)
        if run is None:
            raise HTTPException(404, "Run not found")
        changed = service.cancel_run(db, run)
        if changed:
            db.commit()
        return CancelRunResult(run=RunOut.model_validate(run), changed=changed)


def _retry_tasks(db: Session, run: OrchRun, user_id: int, *, task_id: str | None = None) -> RetryResult:
    try:
        task_ids = service.retry_tasks(db, run, user_id, task_id=task_id)
    except InvalidTransition as exc:
        raise HTTPException(409, str(exc)) from exc
    result = RetryResult(changed=bool(task_ids), run_id=run.id, task_ids=task_ids)
    if task_ids:
        db.commit()
    return result


@router.post("/runs/{run_id}/retry", response_model=RetryResult)
def retry_run(run_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        run = service.get_run(db, workspace_id, run_id, lock=True)
        if run is None:
            raise HTTPException(404, "Run not found")
        return _retry_tasks(db, run, user.id)


@router.post("/tasks/{task_id}/retry", response_model=RetryResult)
def retry_task(task_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        run_id = db.scalar(select(OrchTask.run_id).where(OrchTask.workspace_id == workspace_id, OrchTask.id == task_id))
        if run_id is None:
            raise HTTPException(404, "Task not found")
        run = service.get_run(db, workspace_id, run_id, lock=True)
        if run is None:
            raise HTTPException(404, "Task not found")
        return _retry_tasks(db, run, user.id, task_id=task_id)


@router.post("/gates/{gate_id}/decide", response_model=GateOut)
def decide_gate(gate_id: str, payload: GateDecision, user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    with _workspace_session(db, user) as workspace_id:
        gate = db.scalar(select(OrchGate).where(
            OrchGate.workspace_id == workspace_id, OrchGate.id == gate_id,
        ).with_for_update())
        if gate is None:
            raise HTTPException(404, "Gate not found")
        if gate.kind == questions.KIND:
            raise HTTPException(409, detail={"code": "worker_question_requires_answer"})
        if gate.status != "pending":
            raise HTTPException(409, "Gate is no longer pending")

        status = "approved" if payload.decision == "approve" else "denied"
        transition_gate(gate, status, utcnow(), f"gate_{status}")
        gate.decision_by = user.id
        gate.decision_note = payload.note
        db.commit()
        return GateOut.model_validate(gate)


@report_router.post("/dispatches/{dispatch_id}/questions", response_model=GateOut)
def ask_worker_question(dispatch_id: str, payload: WorkerAsk, node: AgentNode = Depends(node_from_token),
                        db: Session = Depends(get_db)):
    with workspace_scope(node.workspace_id):
        apply_workspace_scope(db.connection())
        gate = questions.worker_question(db, node.workspace_id, node.id, dispatch_id, payload, text=payload.question)
        result = GateOut.model_validate(gate)
        db.commit()
        return result


@report_router.post("/dispatches/{dispatch_id}/questions/read", response_model=GateOut)
def read_worker_question(dispatch_id: str, payload: WorkerQuestionProof, node: AgentNode = Depends(node_from_token),
                         db: Session = Depends(get_db)):
    with workspace_scope(node.workspace_id):
        apply_workspace_scope(db.connection())
        return GateOut.model_validate(questions.worker_question(db, node.workspace_id, node.id, dispatch_id, payload))


@router.post("/gates/{gate_id}/answer", response_model=GateOut)
def answer_worker_question(gate_id: str, payload: WorkerAnswer, user: User = Depends(current_user),
                           db: Session = Depends(get_db)):
    with _workspace_session(db, user) as tenant:
        gate = questions.answer(db, tenant, user.id, str(payload.dispatch_id), payload.request_key, gate_id, payload.answer)
        result = GateOut.model_validate(gate)
        db.commit()
        return result
