from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.database import get_db
from app.main import app
from app.models import utcnow
from app.orch.leases import reclaim_expired_leases
from app.orch.models import OrchDispatch, OrchGate, OrchRun, OrchTask
from app.orch.service import evaluate_run, get_run
from app.orch.state import transition_dispatch, transition_gate, transition_run, transition_task
from app.tenancy import workspace_scope
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401


ORCH = "/api/v1/fleet/orch"
RUNS = f"{ORCH}/runs"
CHAIN = [
    {"key": "first", "title": "First", "provider": "hermes", "payload": {"keep_snake_case": 1}},
    {"key": "second", "title": "Second", "dependsOn": ["first"]},
    {"key": "third", "title": "Third", "dependsOn": ["second"]},
]


@pytest.fixture
def orch_client(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core"))
    return client


@pytest.fixture
def sessions(orch_client):
    dependency = app.dependency_overrides[get_db]()
    try:
        return sessionmaker(next(dependency).get_bind(), autoflush=False, expire_on_commit=False)
    finally:
        dependency.close()


def register(client, username):
    response = client.post("/api/v1/auth/register", json={"username": username, "password": "password123"})
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def owner(orch_client):
    return register(orch_client, "orch_owner")


def create(client, headers, tasks=CHAIN, **options):
    return client.post(RUNS, headers=headers, json={"title": "Orchestrate", "tasks": tasks, **options})


@pytest.fixture
def run(orch_client, owner):
    response = create(orch_client, owner)
    assert response.status_code == 201, response.text
    return response.json()


def tree(client, headers, run):
    response = client.get(f"{RUNS}/{run['id']}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def tasks_by_key(result):
    return {task["key"]: task for task in result["tasks"]}


def statuses(result):
    return {task["key"]: task["status"] for task in result["tasks"]}


def set_task_running(task, now):
    if task.status == "pending":
        transition_task(task, "ready", now, "dependencies_succeeded")
    transition_task(task, "dispatched", now, "dispatch_created")
    transition_task(task, "running", now, "execution_started")


def add_dispatch(db, task, *, attempt=1, status="leased", expires=None):
    dispatch = OrchDispatch(
        id=str(uuid4()), workspace_id=task.workspace_id, run_id=task.run_id, task_id=task.id,
        node_id=str(uuid4()), provider="hermes", status="queued", attempt=attempt, lease_expires_at=expires,
    )
    if status in {"leased", "running", "succeeded"}:
        transition_dispatch(dispatch, "leased", utcnow(), "lease_acquired")
    if status in {"running", "succeeded"}:
        transition_dispatch(dispatch, "running", utcnow(), "execution_started")
    if status == "succeeded":
        transition_dispatch(dispatch, "succeeded", utcnow(), "execution_succeeded")
    db.add(dispatch)
    return dispatch.id


def add_gate(db, run, task_id=None):
    gate = OrchGate(id=str(uuid4()), workspace_id=run["workspaceId"], run_id=run["id"], task_id=task_id,
                    kind="merge", risk="high", summary="Approve merge")
    db.add(gate)
    return gate.id


@pytest.mark.parametrize("order", ["declared", "reverse", "tied_timestamps"])
def test_create_run_and_inline_chain(orch_client, owner, sessions, order):
    response = create(orch_client, owner, tasks=CHAIN[::-1] if order == "reverse" else CHAIN)
    assert response.status_code == 201, response.text
    run = response.json()
    if order == "tied_timestamps":
        # Distinct tasks in the same insert batch can have identical timestamps.
        with sessions.begin() as db:
            db.execute(update(OrchTask).where(OrchTask.run_id == run["id"]).values(created_at=utcnow()))
    result = tree(orch_client, owner, run)
    assert result["run"] == run
    assert run["status"] == "running"
    assert run["result"]["reason"] == "tasks_ready"
    assert statuses(result) == {"first": "ready", "second": "pending", "third": "pending"}
    tasks = tasks_by_key(result)
    first = tasks["first"]
    assert first["maxAttempts"] == 2 and first["attempts"] == 0
    assert first["isolation"] == "worktree" and first["provider"] == "hermes"
    assert first["payload"] == {"keep_snake_case": 1}
    assert first["result"]["reason"] == "dependencies_succeeded"
    assert {key: task["dependsOn"] for key, task in tasks.items()} == {
        "first": [], "second": ["first"], "third": ["second"],
    }
    assert result["gates"] == []
    assert all(task["dispatches"] == [] for task in result["tasks"])


def test_create_run_client_key_is_idempotent(orch_client, owner, sessions):
    options = {"clientRunKey": "stable", "projectKey": "project", "budget": {"maxDispatches": 3, "maxSeconds": 10}}
    first = create(orch_client, owner, **options)
    retry = create(orch_client, owner, **options)
    assert first.status_code == 201 and retry.status_code == 200
    assert first.json() == retry.json()
    assert retry.json()["clientRunKey"] == options["clientRunKey"]
    assert retry.json()["projectKey"] == options["projectKey"]
    assert retry.json()["budget"] == options["budget"]
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 1
        assert db.scalar(select(func.count()).select_from(OrchTask)) == 3


@pytest.mark.parametrize(("tasks", "message"), [
    ([{"key": "a", "title": "A", "dependsOn": ["b"]}, {"key": "b", "title": "B", "dependsOn": ["a"]}], "cycle"),
    ([{"key": "a", "title": "A", "dependsOn": ["missing"]}], "unknown task"),
    ([{"key": "a", "title": "A", "dependsOn": ["a"]}], "cycle"),
    ([{"key": "a", "title": "A"}, {"key": "a", "title": "B"}], "unique"),
])
def test_invalid_dag_leaves_no_run(orch_client, owner, tasks, message):
    response = create(orch_client, owner, tasks)
    assert response.status_code == 422
    assert message in response.json()["detail"][0]["message"]
    assert orch_client.get(RUNS, headers=owner).json()["items"] == []


def test_evaluate_unblocks_next_task_and_is_idempotent(orch_client, owner, run, sessions):
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    with sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"], lock=True)
        task = db.get(OrchTask, first["id"])
        now = utcnow()
        set_task_running(task, now)
        transition_task(task, "succeeded", now, "checks_passed")
        evaluate_run(db, stored)

    advanced = tree(orch_client, owner, run)
    assert statuses(advanced) == {"first": "succeeded", "second": "ready", "third": "pending"}
    with sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"], lock=True)
        evaluate_run(db, stored)
    assert tree(orch_client, owner, run) == advanced


def test_all_tasks_succeeded_finishes_run(orch_client, owner, run, sessions):
    tasks = tasks_by_key(tree(orch_client, owner, run))
    with sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"], lock=True)
        for key in ("first", "second", "third"):
            task = db.get(OrchTask, tasks[key]["id"])
            assert task.status == "ready"
            now = utcnow()
            set_task_running(task, now)
            transition_task(task, "succeeded", now, "checks_passed")
            evaluate_run(db, stored)

    finished = tree(orch_client, owner, run)["run"]
    assert finished["status"] == "succeeded"
    assert finished["summary"] == {"taskCounts": {"succeeded": 3}}
    assert finished["finishedAt"] == finished["updatedAt"]


def test_exhausted_task_fails_run_and_skips_blocked_tasks(orch_client, owner, sessions):
    run = create(orch_client, owner, tasks=[*CHAIN, {"key": "independent", "title": "Independent"}]).json()
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    with sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"], lock=True)
        task = db.get(OrchTask, first["id"])
        now = utcnow()
        set_task_running(task, now)
        transition_task(task, "failed", now, "execution_failed")
        task.attempts = task.max_attempts - 1
        evaluate_run(db, stored)
        assert task.status == "ready" and task.finished_at is None
        assert stored.status == "running"

        set_task_running(task, now)
        transition_task(task, "failed", now, "execution_failed")
        task.attempts = task.max_attempts
        evaluate_run(db, stored)

    failed = tree(orch_client, owner, run)
    assert statuses(failed) == {"first": "failed", "second": "skipped", "third": "skipped", "independent": "ready"}
    assert failed["run"]["status"] == "failed"
    assert failed["run"]["summary"] == {"taskCounts": {"failed": 1, "skipped": 2, "ready": 1}}
    assert tasks_by_key(failed)["second"]["result"]["reason"] == "dependency_unsuccessful"


def test_cancel_is_atomic_and_leaves_finished_records_untouched(orch_client, owner, run, sessions):
    tasks = tasks_by_key(tree(orch_client, owner, run))
    first, second = tasks["first"], tasks["second"]
    with sessions.begin() as db:
        task = db.get(OrchTask, first["id"])
        now = utcnow()
        set_task_running(task, now)
        transition_task(task, "succeeded", now, "checks_passed")
        add_dispatch(db, task, status="succeeded")
        task = db.get(OrchTask, second["id"])
        add_dispatch(db, task, status="queued")
        add_dispatch(db, task, attempt=2, status="running", expires=now - timedelta(seconds=1))

    cancel = f"{RUNS}/{run['id']}/cancel"
    first_cancel = orch_client.post(cancel, headers=owner)
    second_cancel = orch_client.post(cancel, headers=owner)
    assert first_cancel.status_code == second_cancel.status_code == 200
    assert first_cancel.json()["changed"] is True
    assert second_cancel.json() == {**first_cancel.json(), "changed": False}

    canceled = tree(orch_client, owner, run)
    assert statuses(canceled) == {"first": "succeeded", "second": "canceled", "third": "canceled"}
    assert canceled["run"]["status"] == "canceled"
    tasks = tasks_by_key(canceled)
    assert tasks["first"]["dispatches"][0]["status"] == "succeeded"
    assert len(tasks["second"]["dispatches"]) == 2
    for dispatch in tasks["second"]["dispatches"]:
        assert dispatch["status"] == "canceled"
        assert dispatch["result"]["reason"] == "run_canceled"
        assert dispatch["updatedAt"] == dispatch["endedAt"]
    assert reclaim_expired_leases(sessions) == 0


def test_expired_lease_retries_once_then_fails_run(orch_client, owner, run, sessions):
    task_id = tasks_by_key(tree(orch_client, owner, run))["first"]["id"]
    now = utcnow() + timedelta(seconds=2)
    with sessions.begin() as db:
        task = db.get(OrchTask, task_id)
        transition_task(task, "dispatched", utcnow(), "dispatch_created")
        add_dispatch(db, task, status="leased", expires=now - timedelta(seconds=1))

    assert reclaim_expired_leases(sessions, now=now) == 1
    assert reclaim_expired_leases(sessions, now=now) == 0
    retried = tree(orch_client, owner, run)
    task = tasks_by_key(retried)["first"]
    assert (task["status"], task["attempts"], task["errorCode"], task["finishedAt"]) == (
        "ready", 1, "lease_expired", None,
    )
    assert retried["run"]["status"] == "running"
    old_dispatch = task["dispatches"][0]
    assert old_dispatch["status"] == "expired" and old_dispatch["errorCode"] == "lease_expired"
    assert old_dispatch["startedAt"] is None and old_dispatch["endedAt"] == old_dispatch["updatedAt"]

    with sessions.begin() as db:
        task = db.get(OrchTask, task_id)
        set_task_running(task, now)
        add_dispatch(db, task, attempt=2, status="running", expires=now)

    assert reclaim_expired_leases(sessions, now=now) == 0
    later = now + timedelta(seconds=1)
    assert reclaim_expired_leases(sessions, now=later) == 1
    assert reclaim_expired_leases(sessions, now=later) == 0
    exhausted = tree(orch_client, owner, run)
    task = tasks_by_key(exhausted)["first"]
    assert (task["status"], task["attempts"]) == ("failed", 2)
    assert exhausted["run"]["status"] == "failed"
    assert task["finishedAt"] == task["updatedAt"]
    assert task["dispatches"][0] == old_dispatch
    assert task["dispatches"][1]["status"] == "expired"


def test_gate_approved_then_conflict(orch_client, owner, run, sessions):
    with sessions.begin() as db:
        gate_id = add_gate(db, run)
    decide = f"{ORCH}/gates/{gate_id}/decide"
    response = orch_client.post(decide, headers=owner, json={"decision": "approve", "note": "Reviewed"})
    assert response.status_code == 200, response.text
    item = response.json()
    assert item["status"] == "approved"
    assert item["decisionNote"] == "Reviewed"
    assert item["decisionBy"] == run["initiatorUserId"]
    assert item["updatedAt"] == item["decidedAt"]
    assert item["result"]["reason"] == "gate_approved"
    assert orch_client.post(decide, headers=owner, json={"decision": "deny"}).status_code == 409
    assert tree(orch_client, owner, run)["gates"] == [item]


def test_list_runs_uses_stable_cursor_and_status_filter(orch_client, owner, run, sessions):
    other = create(orch_client, owner).json()
    canceled = create(orch_client, owner).json()
    orch_client.post(f"{RUNS}/{canceled['id']}/cancel", headers=owner)
    with sessions.begin() as db:
        db.execute(update(OrchRun).values(created_at=utcnow()))
    expected_ids = sorted([run["id"], other["id"]], reverse=True)
    first = orch_client.get(RUNS, headers=owner, params={"status": "running", "limit": 1}).json()
    assert [item["id"] for item in first["items"]] == expected_ids[:1]
    second = orch_client.get(
        RUNS, headers=owner, params={"status": "running", "limit": 1, "cursor": first["nextCursor"]},
    ).json()
    assert [item["id"] for item in second["items"]] == expected_ids[1:]
    assert second["nextCursor"] is None


def test_jwt_and_workspace_isolation(orch_client, owner, sessions):
    other = register(orch_client, "orch_other")
    run = create(orch_client, owner, clientRunKey="workspace-scoped").json()
    with sessions.begin() as db:
        gate_id = add_gate(db, run)
    assert orch_client.get(RUNS).status_code == 401
    assert orch_client.get(RUNS, headers={"Authorization": "Bearer sn_live_fake"}).status_code == 401
    assert orch_client.get(RUNS, headers=other).json()["items"] == []
    assert orch_client.get(f"{RUNS}/{run['id']}", headers=other).status_code == 404
    assert orch_client.get(RUNS, headers=other, params={"cursor": run["id"]}).status_code == 422
    assert orch_client.post(f"{RUNS}/{run['id']}/cancel", headers=other).status_code == 404
    assert orch_client.post(f"{ORCH}/gates/{gate_id}/decide", headers=other,
                            json={"decision": "deny"}).status_code == 404
    created = create(orch_client, other, clientRunKey="workspace-scoped")
    assert created.status_code == 201 and created.json()["id"] != run["id"]


def test_state_whitelists_reject_invalid_jumps():
    now = utcnow()
    with pytest.raises(ValueError):
        transition_run(OrchRun(status="queued"), "succeeded", now, "invalid")
    with pytest.raises(ValueError):
        transition_task(OrchTask(status="pending"), "running", now, "invalid")
    with pytest.raises(ValueError):
        transition_task(OrchTask(status="dispatched"), "failed", now, "invalid")
    with pytest.raises(ValueError):
        transition_task(OrchTask(status="failed", attempts=2, max_attempts=2), "ready", now, "invalid")
    with pytest.raises(ValueError):
        transition_dispatch(OrchDispatch(status="queued"), "expired", now, "invalid")
    with pytest.raises(ValueError):
        transition_gate(OrchGate(status="denied"), "approved", now, "invalid")


def test_postgres_rls_and_worker_skip_locked(postgres_client, postgres_sessions):
    owners = [register(postgres_client, username) for username in ("orch_pg_a", "orch_pg_b")]
    runs = [create(postgres_client, owner, tasks=CHAIN[:1], clientRunKey="same").json() for owner in owners]
    now = utcnow() + timedelta(seconds=2)
    for owner, run in zip(owners, runs):
        task_id = tree(postgres_client, owner, run)["tasks"][0]["id"]
        with workspace_scope(run["workspaceId"]), postgres_sessions.begin() as db:
            task = db.get(OrchTask, task_id)
            transition_task(task, "dispatched", utcnow(), "dispatch_created")
            add_dispatch(db, task, expires=now - timedelta(seconds=1))
            add_gate(db, run, task_id)

    first, second = runs
    for model in (OrchRun, OrchTask, OrchDispatch, OrchGate):
        with postgres_sessions() as db:
            assert db.scalars(select(model.id)).all() == []
        with workspace_scope(first["workspaceId"]), postgres_sessions() as db:
            assert db.scalars(select(model.workspace_id)).all() == [first["workspaceId"]]
            with pytest.raises(DBAPIError) as error:
                db.execute(update(model).values(workspace_id=second["workspaceId"]))
            assert error.value.orig.sqlstate == "42501"

    assert postgres_client.get(f"{RUNS}/{first['id']}", headers=owners[1]).status_code == 404
    engine = create_engine(postgres_sessions.kw["bind"].url)
    worker = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    try:
        with workspace_scope(first["workspaceId"]), postgres_sessions.begin() as db:
            assert get_run(db, first["workspaceId"], first["id"], lock=True) is not None
            assert reclaim_expired_leases(worker, now=now) == 1
        assert reclaim_expired_leases(worker, now=now) == 1
        assert reclaim_expired_leases(worker, now=now) == 0
    finally:
        engine.dispose()

    for owner, run in zip(owners, runs):
        task = tree(postgres_client, owner, run)["tasks"][0]
        assert task["attempts"] == 1 and task["status"] == "ready"
