import asyncio
from datetime import datetime

import pytest

from app.models import utcnow
from app.orch.leases import sweep_leases
from app.orch.models import OrchDispatch, OrchRun, OrchTask
from app.orch.service import evaluate_run
from app.orch.state import transition_dispatch, transition_run, transition_task
from test_orch import (
    CHAIN, ORCH, RUNS, add_dispatch, create, orch_client, owner, register, run, sessions, set_task_running, statuses,
    tasks_by_key, tree,
)
from test_orch_dispatch import hub, node, report, set_dispatch_enabled, task_for


def task_retry_url(task):
    return f"{ORCH}/tasks/{task['id']}/retry"


def fail_task(task, now):
    set_task_running(task, now)
    task.attempts = task.max_attempts
    task.result_json = {"summary": "Failed checks"}
    task.session_id = "old-session"
    transition_task(task, "failed", now, "checks_failed")


@pytest.mark.parametrize("terminal", ["failed", "succeeded", "canceled"])
def test_retry_task_reopens_a_finished_run(orch_client, owner, run, sessions, terminal):
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    now = utcnow()
    with sessions.begin() as db:
        task = db.get(OrchTask, first["id"])
        fail_task(task, now)
        dispatch_id = add_dispatch(db, task, attempt=2, status="running")
        db.flush()
        transition_dispatch(db.get(OrchDispatch, dispatch_id), "failed", now, "checks_failed")
        transition_run(db.get(OrchRun, run["id"]), terminal, now, "finished")

    before = tree(orch_client, owner, run)
    retry = orch_client.post(task_retry_url(first), headers=owner)
    assert retry.status_code == 200, retry.text
    assert retry.json() == {"changed": True, "runId": run["id"], "taskIds": [first["id"]]}

    after = tree(orch_client, owner, run)
    before_tasks, after_tasks = tasks_by_key(before), tasks_by_key(after)
    task = after_tasks["first"]
    assert (task["status"], task["attempts"]) == ("ready", 0)
    for field in ("result", "errorCode", "sessionId", "finishedAt"):
        assert task[field] is None
    assert task["dispatches"] == before_tasks["first"]["dispatches"]
    for key in ("second", "third"):
        assert after_tasks[key] == before_tasks[key]
    assert after["run"]["status"] == "running" and after["run"]["finishedAt"] is None
    audit, = after["run"]["result"]["manualRetries"]
    assert audit["userId"] == run["initiatorUserId"]
    assert audit["previousRunStatus"] == terminal
    assert audit["previousTaskStatuses"] == {first["id"]: "failed"}
    assert datetime.fromisoformat(audit["at"]) == datetime.fromisoformat(after["run"]["updatedAt"])

    repeat = orch_client.post(task_retry_url(first), headers=owner)
    assert repeat.status_code == 200, repeat.text
    assert repeat.json() == {"changed": False, "runId": run["id"], "taskIds": []}
    assert tree(orch_client, owner, run) == after


@pytest.mark.parametrize("status", ["pending", "ready", "dispatched", "running", "succeeded", "canceled"])
def test_retry_task_with_other_status_is_a_noop(orch_client, owner, run, sessions, status):
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    with sessions.begin() as db:
        db.get(OrchTask, first["id"]).status = status

    before = tree(orch_client, owner, run)
    response = orch_client.post(task_retry_url(first), headers=owner)
    assert response.status_code == 200, response.text
    assert response.json() == {"changed": False, "runId": run["id"], "taskIds": []}
    assert tree(orch_client, owner, run) == before


def test_retry_rejects_an_invalid_run_transition(orch_client, owner, run, sessions):
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    with sessions.begin() as db:
        fail_task(db.get(OrchTask, first["id"]), utcnow())
        db.get(OrchRun, run["id"]).status = "queued"

    before = tree(orch_client, owner, run)
    for url in (task_retry_url(first), f"{RUNS}/{run['id']}/retry"):
        response = orch_client.post(url, headers=owner)
        assert response.status_code == 409, response.text
    assert tree(orch_client, owner, run) == before


def test_retry_run_requeues_failed_and_skipped_tasks(orch_client, owner, sessions):
    tasks = [*CHAIN, {"key": "independent", "title": "Independent"}, {"key": "done", "title": "Done"}]
    run = create(orch_client, owner, tasks=tasks, defaultNodeId="assigned-node").json()
    before = {task["key"]: task for task in tree(orch_client, owner, run)["tasks"]}
    with sessions.begin() as db:
        now = utcnow()
        for key in ("first", "independent"):
            fail_task(db.get(OrchTask, before[key]["id"]), now)
        done = db.get(OrchTask, before["done"]["id"])
        set_task_running(done, now)
        transition_task(done, "succeeded", now, "checks_passed")
        evaluate_run(db, db.get(OrchRun, run["id"]), now=now)

    failed = tree(orch_client, owner, run)
    assert statuses(failed) == {
        "first": "failed", "second": "skipped", "third": "skipped", "independent": "failed", "done": "succeeded",
    }
    url = f"{RUNS}/{run['id']}/retry"
    retry = orch_client.post(url, headers=owner)
    assert retry.status_code == 200, retry.text
    assert retry.json() == {
        "changed": True, "runId": run["id"], "taskIds": [task["id"] for task in failed["tasks"] if task["key"] != "done"],
    }

    after = tree(orch_client, owner, run)
    assert statuses(after) == {
        "first": "ready", "second": "pending", "third": "pending", "independent": "ready", "done": "succeeded",
    }
    assert after["run"]["status"] == "running"
    assert after["run"]["summary"] == {"defaultNodeId": "assigned-node"}
    for previous, task in zip(failed["tasks"], after["tasks"], strict=True):
        if task["key"] == "done":
            assert task == previous
        else:
            assert (task["attempts"], task["result"], task["finishedAt"]) == (0, None, None)

    repeat = orch_client.post(url, headers=owner)
    assert repeat.status_code == 200, repeat.text
    assert repeat.json() == {"changed": False, "runId": run["id"], "taskIds": []}
    assert tree(orch_client, owner, run) == after


def test_retry_skipped_task_waits_for_its_failed_dependency(orch_client, owner, run, sessions):
    tasks = tasks_by_key(tree(orch_client, owner, run))
    first, second = tasks["first"], tasks["second"]
    with sessions.begin() as db:
        now = utcnow()
        fail_task(db.get(OrchTask, first["id"]), now)
        evaluate_run(db, db.get(OrchRun, run["id"]), now=now)

    retry = orch_client.post(task_retry_url(second), headers=owner)
    assert retry.status_code == 200, retry.text
    assert retry.json()["changed"] is True
    after = tree(orch_client, owner, run)
    assert after["run"]["status"] == "running"
    assert statuses(after) == {"first": "failed", "second": "pending", "third": "skipped"}
    assert orch_client.post(task_retry_url(second), headers=owner).json()["changed"] is False

    retry_dependency = orch_client.post(task_retry_url(first), headers=owner)
    assert retry_dependency.status_code == 200, retry_dependency.text
    with sessions.begin() as db:
        now = utcnow()
        task = db.get(OrchTask, first["id"])
        set_task_running(task, now)
        transition_task(task, "succeeded", now, "checks_passed")
        evaluate_run(db, db.get(OrchRun, run["id"]), now=now)

    after = tree(orch_client, owner, run)
    assert statuses(after) == {"first": "succeeded", "second": "ready", "third": "skipped"}
    assert [entry["previousTaskStatuses"] for entry in after["run"]["result"]["manualRetries"]] == [
        {second["id"]: "skipped"}, {first["id"]: "failed"},
    ]


def test_retry_routes_are_workspace_scoped(orch_client, owner, run, sessions):
    other = register(orch_client, "orch_retry_other")
    first = tasks_by_key(tree(orch_client, owner, run))["first"]
    with sessions.begin() as db:
        fail_task(db.get(OrchTask, first["id"]), utcnow())

    before = tree(orch_client, owner, run)
    for url in (task_retry_url(first), f"{RUNS}/{run['id']}/retry"):
        assert orch_client.post(url).status_code == 401
        assert orch_client.post(url, headers=other).status_code == 404
    assert tree(orch_client, owner, run) == before


def test_retried_task_is_dispatched_and_gets_its_full_attempt_budget(
    orch_client, owner, node, hub, monkeypatch, sessions,
):
    node_id, node_headers = node
    run = create(orch_client, owner, tasks=[
        task_for(node_id, key="retry"), task_for(node_id, key="other"), {"key": "unassigned", "title": "Unassigned"},
    ]).json()
    tasks = tasks_by_key(tree(orch_client, owner, run))
    retry, other = tasks["retry"], tasks["other"]
    with sessions.begin() as db:
        now = utcnow()
        for item in (retry, other):
            fail_task(db.get(OrchTask, item["id"]), now)
        evaluate_run(db, db.get(OrchRun, run["id"]), now=now)

    set_dispatch_enabled(monkeypatch, True)
    response = orch_client.post(task_retry_url(retry), headers=owner)
    assert response.status_code == 200, response.text
    asyncio.run(sweep_leases(sessions, hub=hub))
    first_call, = hub.calls
    first_frame = first_call[2]
    assert (first_frame["taskId"], first_frame["attempt"]) == (retry["id"], 1)
    failure = report(orch_client, node_headers, first_frame["dispatchId"], state="failed")
    assert failure.status_code == 200, failure.text
    assert failure.json()["changed"] is True
    second_frame = hub.calls[-1][2]
    assert (second_frame["taskId"], second_frame["attempt"]) == (retry["id"], 2)
    assert tree(orch_client, owner, run)["run"]["status"] == "running"

    success = report(orch_client, node_headers, second_frame["dispatchId"])
    assert success.status_code == 200, success.text
    assert success.json()["changed"] is True
    after = tree(orch_client, owner, run)
    assert statuses(after) == {"retry": "succeeded", "other": "failed", "unassigned": "ready"}
    assert after["run"]["status"] == "failed"
    audit, = after["run"]["result"]["manualRetries"]
    assert audit["previousTaskStatuses"] == {retry["id"]: "failed"}
