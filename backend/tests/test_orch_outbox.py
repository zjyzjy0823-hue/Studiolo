"""Durable dispatch contract: commit before transport, stable identity, fenced execution."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from threading import Lock

import pytest
from sqlalchemy import event, select

from app import runtime_mode
from app.models import utcnow
from app.orch import leases
from app.orch.models import OrchDispatchCommand, OrchRun
from app.orch.outbox import dispatch_due_commands
from app.tenancy import workspace_scope
from test_orch import create, orch_client, owner, sessions, tree  # noqa: F401
from test_orch_dispatch import (  # noqa: F401
    BASE_SHA,
    create_run,
    hub,
    node,
    report,
    task_for,
    worktree_receipt,
)


@pytest.fixture
def outbox(orch_client, hub, monkeypatch):
    monkeypatch.setattr(
        runtime_mode, "runtime_config",
        replace(runtime_mode.runtime_config, orch_dispatch_enabled=True, orch_outbox_enabled=True),
    )

    # The legacy FakeHub historically asserted the caller was in a database
    # workspace context. The post-commit courier needs only its explicit IDs.
    original_rpc = hub.call_node_rpc

    async def capture(workspace_id, node_id, frame, **kwargs):
        with workspace_scope(workspace_id):
            return await original_rpc(workspace_id, node_id, frame, **kwargs)

    monkeypatch.setattr(hub, "call_node_rpc", capture)


def submit(client, owner, node_id, **kwargs):
    task = task_for(node_id, isolation="worktree")
    task["baseSha"] = BASE_SHA
    return create_run(client, owner, [task], **kwargs)


def command(sessions, run):
    with workspace_scope(run["workspaceId"]), sessions() as db:
        db_cmd, = db.scalars(select(OrchDispatchCommand)).all()
        return {
            "id": db_cmd.operation_id,
            "state": db_cmd.state,
            "payload": db_cmd.payload,
        }


def start(client, auth, operation_id, **fields):
    reply = client.post(f"/api/v1/orch/dispatches/{operation_id}/start", headers=auth,
                        json={"sessionId": "local-session", **fields})
    assert reply.status_code == 200, reply.text
    return reply.json()


def prepare(sessions, hub, **kwargs):
    return asyncio.run(dispatch_due_commands(sessions, hub=hub, **kwargs))


def accepted(frame):
    return {**worktree_receipt(frame["dispatchId"]), "operationId": frame["operationId"],
            "deliveryFence": frame["deliveryFence"], "nodeState": "prepared"}


def test_submission_is_durable_before_transport(orch_client, owner, node, hub, sessions, outbox):
    run = submit(orch_client, owner, node[0], clientRunKey="outbox-submit")
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    local = command(sessions, run)
    assert hub.calls == []
    assert local["id"] == dispatch["id"]
    assert local["state"] == "submitted"
    assert local["payload"]["cwd"] == "/work/repo"
    assert local["payload"]["baseSha"] == BASE_SHA

    # Same client operation must not enqueue a second dispatch.
    replay = create(orch_client, owner, [task_for(node[0], isolation="worktree")],
                    clientRunKey="outbox-submit")
    assert replay.status_code == 200 and replay.json()["id"] == run["id"]
    assert command(sessions, run) == local

    # Track pool checkout independently of the observer's own connection.
    pool = sessions.kw["bind"].pool
    checked = set()
    guard = Lock()

    def checkout(_conn, record, _proxy):
        with guard:
            checked.add(id(record))

    def checkin(_conn, record):
        with guard:
            checked.discard(id(record))

    def answer(frame):
        with guard:
            assert not checked, "Transport was invoked while a database connection was checked out"
        assert command(sessions, run)["state"] == "preparing"
        return accepted(frame)

    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        hub.reply = answer
        prepare(sessions, hub)
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)

    assert command(sessions, run)["state"] == "prepared"
    _, _, frame, _ = hub.calls[0]
    assert frame["operationId"] == frame["dispatchId"] == local["id"]
    assert type(frame["deliveryFence"]) is int and frame["deliveryFence"] > 0
    assert hub.required_capabilities == ["orch.dispatch.v2"]


def test_outbox_write_failure_rolls_back_submission(orch_client, owner, node, hub, sessions, outbox):
    engine = sessions.kw["bind"]

    def fail_outbox_insert(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.lstrip().lower().startswith("insert into orch_dispatch_commands"):
            raise RuntimeError("injected dispatch write failure")

    event.listen(engine, "before_cursor_execute", fail_outbox_insert)
    try:
        with pytest.raises(RuntimeError, match="injected dispatch write failure"):
            submit(orch_client, owner, node[0], clientRunKey="rollback-on-enqueue")
    finally:
        event.remove(engine, "before_cursor_execute", fail_outbox_insert)

    with sessions() as db:
        assert db.scalar(select(OrchRun.id).where(OrchRun.client_run_key == "rollback-on-enqueue")) is None
        assert db.scalar(select(OrchDispatchCommand.operation_id)) is None
    assert not hub.calls


def test_unknown_receipt_replays_same_operation_with_new_fence(orch_client, owner, node, hub, sessions, outbox):
    run = submit(orch_client, owner, node[0])
    at = utcnow()
    hub.reply = {"ok": False, "code": "rpc_timeout"}
    prepare(sessions, hub, now=at)
    assert command(sessions, run)["state"] == "unknown"
    first = hub.calls[0][2]
    hub.reply = lambda frame: accepted(frame)
    prepare(sessions, hub, now=at + timedelta(minutes=5))
    assert command(sessions, run)["state"] == "prepared"
    second = hub.calls[1][2]
    assert first["operationId"] == second["operationId"]
    assert first["dispatchId"] == second["dispatchId"]
    assert second["deliveryFence"] > first["deliveryFence"]
    task, = tree(orch_client, owner, run)["tasks"]
    assert len(task["dispatches"]) == 1

    # An old worker/Node receipt cannot authorize execution with its stale fence.
    identity = second["operationId"]
    assert not start(orch_client, node[1], identity, operationId=identity,
                     deliveryFence=first["deliveryFence"])["started"]
    assert not start(orch_client, node[1], identity, operationId="wrong-operation",
                     deliveryFence=second["deliveryFence"])["started"]
    assert not start(orch_client, node[1], identity)["started"]
    receipt = {"operationId": identity, "deliveryFence": second["deliveryFence"]}
    assert start(orch_client, node[1], identity, **receipt)["started"]
    assert command(sessions, run)["state"] == "claimed"
    assert not start(orch_client, node[1], identity, **receipt)["started"]
    rejected = report(orch_client, node[1], identity, operationId=identity, deliveryFence=first["deliveryFence"])
    assert rejected.json() == {"changed": False}
    assert report(orch_client, node[1], identity, **receipt).json() == {"changed": True}
    assert report(orch_client, node[1], identity, **receipt).json() == {"changed": False}


def test_explicit_node_rejection_does_not_retry(orch_client, owner, node, hub, sessions, outbox):
    run = submit(orch_client, owner, node[0])
    at = utcnow()
    hub.reply = {"ok": False, "code": "isolation_unsupported"}
    prepare(sessions, hub, now=at)
    assert command(sessions, run)["state"] == "rejected"
    prepare(sessions, hub, now=at + timedelta(minutes=5))
    assert len(hub.calls) == 1
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert dispatch["errorCode"] == "isolation_unsupported"


def test_late_worker_reply_cannot_overwrite_new_prepared_fence(
    orch_client, owner, node, hub, sessions, outbox, monkeypatch,
):
    run = submit(orch_client, owner, node[0])
    at = utcnow()
    calls = []

    async def scenario():
        began = asyncio.Event()
        release = asyncio.Event()

        async def delayed(_workspace_id, _node_id, frame, **_):
            calls.append(frame)
            if len(calls) == 1:
                began.set()
                await release.wait()
                return {"ok": False, "code": "isolation_unsupported"}
            return accepted(frame)

        monkeypatch.setattr(hub, "call_node_rpc", delayed)
        old_worker = asyncio.create_task(dispatch_due_commands(sessions, hub=hub, now=at))
        try:
            await asyncio.wait_for(began.wait(), 3)
            await dispatch_due_commands(sessions, hub=hub, now=at + timedelta(minutes=5))
        finally:
            release.set()
            await asyncio.wait_for(old_worker, 3)

    asyncio.run(scenario())
    assert len(calls) == 2
    assert calls[0]["operationId"] == calls[1]["operationId"]
    assert calls[1]["deliveryFence"] > calls[0]["deliveryFence"]
    assert command(sessions, run)["state"] == "prepared"


@pytest.mark.parametrize("claimed", [False, True])
def test_expired_outbox_dispatch_parks_without_relaunch(orch_client, owner, node, hub, sessions, outbox, claimed):
    run = submit(orch_client, owner, node[0])
    hub.reply = accepted
    prepare(sessions, hub)
    delivery = hub.calls[0][2]
    op, fence = delivery["operationId"], delivery["deliveryFence"]
    if claimed:
        assert start(orch_client, node[1], op, operationId=op, deliveryFence=fence) == {"started": True}

    asyncio.run(leases.sweep_leases(sessions, hub=hub, now=utcnow() + timedelta(minutes=11)))
    assert command(sessions, run)["state"] == "unknown"
    stored, = tree(orch_client, owner, run)["tasks"]
    dispatch, = stored["dispatches"]
    assert stored["status"] == "failed" and stored["errorCode"] == "dispatch_outcome_unknown"
    assert dispatch["status"] == "expired" and dispatch["deliveryState"] == "unknown"
    assert start(orch_client, node[1], op, operationId=op, deliveryFence=fence) == {"started": False}
    assert report(orch_client, node[1], op, operationId=op, deliveryFence=fence).json() == {"changed": False}
    assert orch_client.post(f"/api/v1/fleet/orch/runs/{run['id']}/retry", headers=owner).status_code == 409
    assert prepare(sessions, hub, now=utcnow() + timedelta(minutes=20)) == 0
    assert len(hub.calls) == 1


def test_paused_courier_keeps_submitted_command(orch_client, owner, node, hub, sessions, outbox, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, orch_dispatch_enabled=False))
    run = submit(orch_client, owner, node[0])
    saved = command(sessions, run)
    assert saved["state"] == "submitted"
    assert prepare(sessions, hub) == 0 and hub.calls == []
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, orch_dispatch_enabled=True))
    hub.reply = accepted
    assert prepare(sessions, hub) == 1
    assert hub.calls[0][2]["operationId"] == saved["id"]


def test_failed_sibling_cannot_invalidate_another_prepared_attempt(orch_client, owner, node, hub, sessions, outbox):
    task_a = task_for(node[0], key="bad", isolation="worktree")
    task_b = task_for(node[0], key="good", isolation="worktree")
    run = create_run(orch_client, owner, [task_a, task_b])
    hub.reply = lambda frame: ({"ok": False, "code": "worktree_prepare_failed"}
                              if frame["taskKey"] == "bad" else accepted(frame))
    assert prepare(sessions, hub) == 2
    detail = tree(orch_client, owner, run)
    assert detail["run"]["status"] == "running"
    tasks = {item["key"]: item for item in detail["tasks"]}
    assert tasks["bad"]["status"] == "failed"
    good, = tasks["good"]["dispatches"]
    fence = {"operationId": good["operationId"], "deliveryFence": good["deliveryFence"]}
    assert start(orch_client, node[1], good["id"], **fence) == {"started": True}
    assert report(orch_client, node[1], good["id"], sessionId="local-session", **fence).json() == {"changed": True}
    detail = tree(orch_client, owner, run)
    assert detail["run"]["status"] == "failed"
    assert {item["key"]: item["status"] for item in detail["tasks"]} == {"bad": "failed", "good": "succeeded"}


@pytest.mark.parametrize("reason", ["host_provider_not_ready", "host_capability_missing"])
def test_previously_unknown_delivery_not_falsely_rejected_on_changed_host_readiness(
    orch_client, owner, node, hub, sessions, outbox, reason,
):
    run = submit(orch_client, owner, node[0])
    at = utcnow()
    hub.reply = {"ok": False, "code": "rpc_timeout"}
    prepare(sessions, hub, now=at)
    hub.reply = {"ok": False, "code": reason}
    prepare(sessions, hub, now=at + timedelta(minutes=1))
    assert command(sessions, run)["state"] == "unknown"
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert task["errorCode"] == "dispatch_outcome_unknown" and dispatch["status"] == "expired"
    prepare(sessions, hub, now=at + timedelta(minutes=5))
    assert len(hub.calls) == 2
