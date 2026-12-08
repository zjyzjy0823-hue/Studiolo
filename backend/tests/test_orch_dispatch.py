import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.config import load_runtime_config
from app.models import utcnow
from app.orch import leases, routes, service
from app.orch.dispatcher import dispatch_ready_tasks
from app.orch.service import get_run
from app.tenancy import current_workspace, workspace_scope
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import create, orch_client, owner, register, sessions, statuses, tasks_by_key, tree  # noqa: F401


WORKTREE_CAPABILITY = "orch.worktree.v1"
BASE_SHA = "0123456789abcdef0123456789abcdef01234567"


def worktree_receipt(dispatch_id, *, worktree_path=None, cwd=None, base_sha=BASE_SHA):
    path = worktree_path or f"/work/.git/studiolo-orch/{dispatch_id}"
    return {"ok": True, "provider": "hermes", "sessionId": "local-session",
            "cwd": cwd or path, "worktreePath": path, "worktreeId": dispatch_id, "baseSha": base_sha}


class FakeHub:
    def __init__(self):
        self.online = set()
        self.calls = []
        self.required_capabilities = []
        self.reply = {"ok": True, "sessionId": "local-session", "provider": "hermes"}

    async def get_online_node(self, workspace_id, node_id):
        assert current_workspace.get() == workspace_id
        return object() if (workspace_id, node_id) in self.online else None

    async def call_node_rpc(self, workspace_id, node_id, frame, *, timeout, required_capability=None):
        assert current_workspace.get() == workspace_id
        self.calls.append((workspace_id, node_id, frame, timeout))
        self.required_capabilities.append(required_capability)
        return self.reply(frame) if callable(self.reply) else self.reply


def set_dispatch_enabled(monkeypatch, enabled):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, orch_dispatch_enabled=enabled))


@pytest.fixture
def hub(monkeypatch):
    fake = FakeHub()
    monkeypatch.setattr(routes, "fleet_hub", fake)
    return fake


@pytest.fixture
def node(orch_client, owner, hub):
    info, headers = _register_node(orch_client, owner)
    hub.online.add((info["workspaceId"], info["id"]))
    return info["id"], headers


def task_for(node_id, *, key="first", depends_on=(), provider="hermes", isolation="shared"):
    return {"key": key, "title": key.title(), "dependsOn": list(depends_on), "provider": provider,
            "isolation": isolation,
            "payload": {"nodeId": node_id, "prompt": "Check the build", "cwd": "/work/repo"}}


def create_run(client, owner, tasks, **options):
    response = create(client, owner, tasks=tasks, **options)
    assert response.status_code == 201, response.text
    return response.json()


def report(client, headers, dispatch_id, **fields):
    return client.post(f"/api/v1/orch/dispatches/{dispatch_id}/report", headers=headers, json={
        "state": "succeeded", "sessionId": "local-session", "turnId": "turn-1",
        "summary": "Build passed", "errorCode": None, "usage": {"in": 1, "out": 2}, **fields,
    })


def dispatch_again(sessions, run, hub):
    with workspace_scope(run["workspaceId"]), sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"])
        return asyncio.run(dispatch_ready_tasks(db, stored, hub=hub))


def test_dispatch_disabled(orch_client, owner, node, hub, monkeypatch, sessions):
    config_env = {"JWT_SECRET": "a-test-key-at-least-16-characters"}
    assert load_runtime_config(config_env).orch_dispatch_enabled is False
    assert load_runtime_config({**config_env, "STUDIOLO_ORCH_DISPATCH": " YES "}).orch_dispatch_enabled is True
    set_dispatch_enabled(monkeypatch, False)
    run = create_run(orch_client, owner, [task_for(node[0])])
    assert dispatch_again(sessions, run, hub) == []
    assert hub.calls == []
    result = tree(orch_client, owner, run)
    assert result["run"]["status"] == "running"
    task, = result["tasks"]
    assert task["status"] == "ready" and task["dispatches"] == []


def test_create_run_dispatches_with_expected_frame(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    now = utcnow()
    run = create_run(orch_client, owner, [task_for(node[0])], clientRunKey="valid")
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert (dispatch["status"], task["status"], task["attempts"]) == ("leased", "dispatched", 0)
    assert dispatch["sessionId"] == task["sessionId"] == "local-session"
    expires_at = datetime.fromisoformat(dispatch["leaseExpiresAt"])
    assert now + timedelta(seconds=600) <= expires_at <= utcnow() + timedelta(seconds=600)
    expected = {"type": "orch.dispatch", "requestId": dispatch["id"], "runId": run["id"], "taskId": task["id"],
                "dispatchId": dispatch["id"], "attempt": 1, "provider": "hermes", "prompt": "Check the build",
                "cwd": "/work/repo", "leaseSeconds": 600,
                "taskKey": task["key"], "taskTitle": task["title"]}
    outbound = hub.calls[0][2]
    assert outbound.get("isolation", "shared") == "shared"
    assert hub.calls == [(run["workspaceId"], node[0],
                          {**expected, **({"isolation": "shared"} if "isolation" in outbound else {})}, 30)]
    assert hub.required_capabilities == [None]
    assert create(orch_client, owner, [task_for(node[0])], clientRunKey="valid").status_code == 200
    assert len(hub.calls) == 1


def test_fake_node_replies_over_the_fleet_websocket(orch_client, owner, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    info, headers = _register_node(orch_client, owner)
    with orch_client.websocket_connect("/ws/fleet/node", headers=headers) as ws, ThreadPoolExecutor() as pool:
        assert ws.receive_json()["type"] == "NodeReady"
        pending = pool.submit(create_run, orch_client, owner, [task_for(info["id"])])
        frame = ws.receive_json()
        assert frame["type"] == "orch.dispatch" and frame["requestId"] == frame["dispatchId"]
        print(json.dumps(frame, ensure_ascii=False))
        ws.send_json({"type": "OrchDispatchResult", "_rpcId": frame["_rpcId"], "ok": True,
                      "sessionId": "local-session", "provider": "hermes"})
        run = pending.result(timeout=5)
        task, = tree(orch_client, owner, run)["tasks"]
        dispatch, = task["dispatches"]
        assert dispatch["id"] == frame["dispatchId"] and dispatch["status"] == "leased"


@pytest.mark.parametrize(("repo", "worktree", "subdirectory"), [
    ("/work/repo", "/work/repo/.git/studiolo-orch/managed", "/work/repo/.git/studiolo-orch/managed/packages/sub"),
    (r"C:\fixtures\repo", r"C:\fixtures\repo\.git\studiolo-orch\managed",
     r"C:\fixtures\repo\.git\studiolo-orch\managed\packages\sub"),
])
def test_default_worktree_sends_pinned_base_and_persists_receipt(
    orch_client, owner, node, hub, monkeypatch, repo, worktree, subdirectory,
):
    set_dispatch_enabled(monkeypatch, True)
    task = task_for(node[0])
    task.pop("isolation")
    task["payload"]["cwd"] = repo
    task["baseSha"] = BASE_SHA
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"], worktree_path=worktree, cwd=subdirectory)

    run = create_run(orch_client, owner, [task])
    stored_task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = stored_task["dispatches"]
    assert stored_task["isolation"] == "worktree"
    assert stored_task["status"] == "dispatched"
    assert dispatch["status"] == "leased"
    assert hub.required_capabilities == [WORKTREE_CAPABILITY]
    frame = hub.calls[0][2]
    assert (frame["isolation"], frame["baseSha"], frame["cwd"]) == ("worktree", BASE_SHA, repo)
    assert dispatch["id"] == dispatch["worktreeId"] == frame["dispatchId"]
    assert dispatch["sessionId"] == "local-session"
    assert (dispatch["cwd"], dispatch["worktreePath"], dispatch["baseSha"]) == (subdirectory, worktree, BASE_SHA)


@pytest.mark.parametrize("defect", ["missing", "base_mismatch", "wrong_id", "cwd_outside", "relative_paths"])
def test_isolated_task_never_leases_without_matching_receipt(orch_client, owner, node, hub, monkeypatch, defect):
    set_dispatch_enabled(monkeypatch, True)

    def malformed(frame):
        receipt = worktree_receipt(frame["dispatchId"])
        if defect == "missing":
            return {"ok": True, "sessionId": "local-session"}
        if defect == "base_mismatch":
            return {**receipt, "baseSha": "f" * 40}
        if defect == "wrong_id":
            return {**receipt, "worktreeId": "some-other-dispatch"}
        if defect == "cwd_outside":
            # A same-prefix sibling is not inside the worktree.
            return {**receipt, "cwd": f'{receipt["worktreePath"]}-sibling'}
        return {**receipt, "cwd": "relative/path", "worktreePath": "relative/path"}

    hub.reply = malformed
    task = {**task_for(node[0], isolation="worktree"), "baseSha": BASE_SHA}
    run = create_run(orch_client, owner, [task])
    stored_task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = stored_task["dispatches"]
    assert dispatch["status"] == "failed" and dispatch["errorCode"]
    assert dispatch["sessionId"] is None and dispatch["worktreeId"] is None
    assert stored_task["sessionId"] is None
    assert hub.required_capabilities == [WORKTREE_CAPABILITY]


def test_advertised_worktree_capability_allows_real_fleet_dispatch(orch_client, owner, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    info, headers = _register_node(orch_client, owner)
    with orch_client.websocket_connect("/ws/fleet/node") as ws, ThreadPoolExecutor() as pool:
        ws.send_json({
            "type": "auth", "token": headers["Authorization"].split(" ", 1)[1],
            "hello": {"adapters": [{"provider": "hermes", "capabilities": [WORKTREE_CAPABILITY]}]},
        })
        assert ws.receive_json()["type"] == "NodeReady"
        pending = pool.submit(create_run, orch_client, owner, [task_for(info["id"], isolation="worktree")])
        frame = ws.receive_json()
        assert frame["type"] == "orch.dispatch" and frame["isolation"] == "worktree"
        receipt = worktree_receipt(frame["dispatchId"])
        ws.send_json({"type": "OrchDispatchResult", "_rpcId": frame["_rpcId"], **receipt})
        run = pending.result(timeout=5)
        task, = tree(orch_client, owner, run)["tasks"]
        dispatch, = task["dispatches"]
        assert dispatch["status"] == "leased" and dispatch["worktreePath"] == receipt["worktreePath"]


def test_older_node_is_not_sent_an_isolated_prompt(orch_client, owner, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    info, headers = _register_node(orch_client, owner)
    with orch_client.websocket_connect("/ws/fleet/node", headers=headers) as ws:
        assert ws.receive_json()["type"] == "NodeReady"
        run = create_run(orch_client, owner, [task_for(info["id"], isolation="worktree")])

    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert (dispatch["status"], dispatch["errorCode"]) == ("failed", "isolation_unsupported")
    assert dispatch["sessionId"] is None and task["sessionId"] is None


def start(client, headers, dispatch_id, session_id="local-session"):
    return client.post(f"/api/v1/orch/dispatches/{dispatch_id}/start", headers=headers,
                       json={"sessionId": session_id})


def test_isolated_rpc_timeout_reuses_queued_id_on_sweep(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = {"ok": False, "code": "rpc_timeout"}
    run = create_run(orch_client, owner, [task_for(node[0], isolation="worktree")])
    task, = tree(orch_client, owner, run)["tasks"]
    queued, = task["dispatches"]
    first_frame = hub.calls[0][2]
    assert task["status"] == "ready" and task["sessionId"] is None
    assert queued["status"] == "queued" and queued["id"] == first_frame["dispatchId"]
    assert queued["result"] == {"reason": "dispatch_ack_unknown", "rpcCode": "rpc_timeout"}

    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])

    async def sweep_twice():
        await leases.sweep_leases(sessions, hub=hub)
        await leases.sweep_leases(sessions, hub=hub)

    asyncio.run(sweep_twice())
    task, = tree(orch_client, owner, run)["tasks"]
    leased, = task["dispatches"]
    assert [call[2] for call in hub.calls] == [first_frame, first_frame]
    assert (task["status"], task["attempts"]) == ("dispatched", 0)
    assert (leased["id"], leased["attempt"], leased["status"]) == (queued["id"], queued["attempt"], "leased")


def test_isolated_start_enforces_node_session_and_one_claim(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])
    run = create_run(orch_client, owner, [task_for(node[0], isolation="worktree")])
    dispatch_id = hub.calls[0][2]["dispatchId"]

    _, other_node = _register_node(orch_client, owner)
    _, other_workspace = _register_node(orch_client, register(orch_client, "other_start_owner"))
    assert start(orch_client, {}, dispatch_id).status_code == 401
    assert start(orch_client, owner, dispatch_id).status_code == 401
    assert start(orch_client, other_node, dispatch_id).status_code == 404
    assert start(orch_client, other_workspace, dispatch_id).status_code == 404
    assert start(orch_client, node[1], dispatch_id, "other-session").json() == {"started": False}

    # A terminal report can't execute the start transition on behalf of an isolated prompt.
    assert report(orch_client, node[1], dispatch_id).json() == {"changed": False}
    response = start(orch_client, node[1], dispatch_id)
    assert response.status_code == 200 and response.json() == {"started": True}
    assert start(orch_client, node[1], dispatch_id).json() == {"started": False}
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert task["status"] == dispatch["status"] == "running"
    assert dispatch["startedAt"] is not None
    assert report(orch_client, node[1], dispatch_id, sessionId="other-session").json() == {"changed": False}
    assert report(orch_client, node[1], dispatch_id).json() == {"changed": True}
    assert tree(orch_client, owner, run)["run"]["status"] == "succeeded"


def test_isolated_start_rejects_elapsed_lease_before_sweeper(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])
    run = create_run(orch_client, owner, [task_for(node[0], isolation="worktree")])
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    # Expiry is enforced by the start endpoint even if the sweeper has not run.
    expiry = datetime.fromisoformat(dispatch["leaseExpiresAt"])
    monkeypatch.setattr(service, "utcnow", lambda: expiry)
    response = start(orch_client, node[1], dispatch["id"])
    assert response.status_code == 200 and response.json() == {"started": False}
    task, = tree(orch_client, owner, run)["tasks"]
    old, = task["dispatches"]
    assert old["status"] == "leased" and old["startedAt"] is None


def test_isolated_claimed_expired_lease_does_not_redispatch(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])
    run = create_run(orch_client, owner, [task_for(node[0], isolation="worktree")])
    dispatch_id = hub.calls[0][2]["dispatchId"]
    assert start(orch_client, node[1], dispatch_id).json() == {"started": True}
    now = utcnow() + timedelta(seconds=601)

    async def sweep_twice():
        await leases.sweep_leases(sessions, hub=hub, now=now)
        await leases.sweep_leases(sessions, hub=hub, now=now)

    asyncio.run(sweep_twice())
    assert report(orch_client, node[1], dispatch_id).json() == {"changed": False}
    result = tree(orch_client, owner, run)
    task, = result["tasks"]
    expired, = task["dispatches"]
    assert (result["run"]["status"], task["status"], expired["status"]) == ("failed", "failed", "expired")
    assert task["errorCode"] == expired["errorCode"] == "dispatch_outcome_unknown"
    assert len(hub.calls) == 1


def test_rejected_dispatch_can_be_retried(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = {"ok": False, "code": "busy", "error": "Node busy"}
    run = create_run(orch_client, owner, [task_for(node[0])])
    task, = tree(orch_client, owner, run)["tasks"]
    assert (task["status"], task["attempts"]) == ("ready", 0)
    rejected, = task["dispatches"]
    assert (rejected["status"], rejected["errorCode"]) == ("failed", "busy")
    assert len(hub.calls) == 1

    hub.reply = {"ok": True, "sessionId": "after-rejection", "provider": "hermes"}
    leased, = dispatch_again(sessions, run, hub)
    assert len(hub.calls) == 2
    assert hub.calls[-1][2]["dispatchId"] == leased
    assert hub.calls[-1][2]["attempt"] == rejected["attempt"] == 1


def test_dispatcher_skips_existing_active_dispatch(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, False)
    run = create_run(orch_client, owner, [task_for(node[0])])
    set_dispatch_enabled(monkeypatch, True)
    with workspace_scope(run["workspaceId"]), sessions.begin() as db:
        stored = get_run(db, run["workspaceId"], run["id"])

        async def dispatch_twice():
            assert len(await dispatch_ready_tasks(db, stored, hub=hub)) == 1
            assert await dispatch_ready_tasks(db, stored, hub=hub) == []

        asyncio.run(dispatch_twice())
    task, = tree(orch_client, owner, run)["tasks"]
    assert len(task["dispatches"]) == len(hub.calls) == 1


def create_chain(client, owner, node_id):
    return create_run(client, owner, [task_for(node_id), task_for(None, key="second", depends_on=["first"])],
                      defaultNodeId=node_id)


def test_success_report_advances_and_dispatches_next_task(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    run = create_chain(orch_client, owner, node[0])
    response = report(orch_client, node[1], hub.calls[0][2]["dispatchId"])
    assert response.status_code == 200 and response.json() == {"changed": True}
    result = tree(orch_client, owner, run)
    assert statuses(result) == {"first": "succeeded", "second": "dispatched"}
    tasks = tasks_by_key(result)
    first, second = tasks["first"], tasks["second"]
    dispatch, = first["dispatches"]
    assert dispatch["status"] == "succeeded" and first["attempts"] == 1
    assert first["result"] == dispatch["result"] == {"reason": "execution_succeeded", "summary": "Build passed",
                                                    "turnId": "turn-1", "usage": {"in": 1, "out": 2}}
    assert len(hub.calls) == 2
    assert hub.calls[-1][1] == node[0] and hub.calls[-1][2]["taskId"] == second["id"]


def test_report_is_idempotent(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    run = create_chain(orch_client, owner, node[0])
    dispatch_id = hub.calls[0][2]["dispatchId"]
    assert report(orch_client, node[1], dispatch_id).json() == {"changed": True}
    advanced = tree(orch_client, owner, run)
    duplicate = report(orch_client, node[1], dispatch_id, state="failed", errorCode="duplicate")
    assert duplicate.status_code == 200 and duplicate.json() == {"changed": False}
    assert len(hub.calls) == 2 and tree(orch_client, owner, run) == advanced


def test_reclaimed_lease_redispatches_and_late_report_is_ignored(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, True)
    run = create_run(orch_client, owner, [task_for(node[0])])
    old_id = hub.calls[0][2]["dispatchId"]
    asyncio.run(leases.sweep_leases(sessions, hub=hub, now=utcnow() + timedelta(seconds=601)))
    task, = tree(orch_client, owner, run)["tasks"]
    old, new = task["dispatches"]
    assert (old["id"], old["status"], new["status"], new["attempt"]) == (old_id, "expired", "leased", 2)
    assert task["attempts"] == 1 and task["status"] == "dispatched"
    assert hub.calls[-1][2]["dispatchId"] == new["id"]
    late = report(orch_client, node[1], old_id)
    assert late.status_code == 200 and late.json() == {"changed": False}
    assert len(hub.calls) == 2


def test_no_node_keeps_task_ready(orch_client, owner, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    run = create_run(orch_client, owner, [task_for(None)])
    task, = tree(orch_client, owner, run)["tasks"]
    assert hub.calls == [] and task["status"] == "ready" and task["dispatches"] == []


def test_unsupported_provider_records_failure_without_rpc(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    run = create_run(orch_client, owner, [task_for(node[0], provider="unknown")])
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert hub.calls == [] and (task["status"], task["attempts"]) == ("ready", 0)
    assert (dispatch["status"], dispatch["errorCode"]) == ("failed", "unsupported_provider")


def test_reaper_scans_ready_runs_when_node_reconnects(orch_client, owner, node, hub, monkeypatch, sessions):
    set_dispatch_enabled(monkeypatch, True)
    online = hub.online.copy()
    hub.online.clear()
    run = create_run(orch_client, owner, [task_for(node[0])], defaultNodeId="ignored-default")
    assert hub.calls == []
    assert statuses(tree(orch_client, owner, run)) == {"first": "ready"}

    hub.online = online

    async def run_sweep():
        await leases.sweep_leases(sessions, hub=hub)
        await leases.sweep_leases(sessions, hub=hub)

    asyncio.run(run_sweep())
    assert len(hub.calls) == 1 and hub.calls[0][1] == node[0]
    assert statuses(tree(orch_client, owner, run)) == {"first": "dispatched"}


def test_report_is_scoped_to_the_dispatch_node(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    create_run(orch_client, owner, [task_for(node[0])])
    dispatch_id = hub.calls[0][2]["dispatchId"]
    _, wrong_node = _register_node(orch_client, owner)
    _, wrong_workspace = _register_node(orch_client, register(orch_client, "other_report_owner"))
    for headers, expected_status in ((owner, 401), (wrong_node, 404), (wrong_workspace, 404)):
        assert report(orch_client, headers, dispatch_id).status_code == expected_status
    assert report(orch_client, node[1], dispatch_id).json() == {"changed": True}


def test_failed_report_retries_once_then_fails_run(orch_client, owner, node, hub, monkeypatch):
    set_dispatch_enabled(monkeypatch, True)
    run = create_chain(orch_client, owner, node[0])
    first_id = hub.calls[0][2]["dispatchId"]
    assert report(orch_client, node[1], first_id, state="failed", errorCode="build_error").json() == {"changed": True}
    assert hub.calls[-1][2]["attempt"] == 2
    retry_id = hub.calls[-1][2]["dispatchId"]
    assert report(orch_client, node[1], retry_id, state="failed", errorCode="build_error").json() == {"changed": True}
    result = tree(orch_client, owner, run)
    assert result["run"]["status"] == "failed"
    assert statuses(result) == {"first": "failed", "second": "skipped"}
    task = tasks_by_key(result)["first"]
    assert task["attempts"] == 2
    assert [dispatch["errorCode"] for dispatch in task["dispatches"]] == ["build_error", "build_error"]


def test_postgres_skips_concurrent_dispatch(postgres_client, postgres_sessions, hub, monkeypatch):
    owner = register(postgres_client, "orch_dispatch_pg")
    node, _ = _register_node(postgres_client, owner)
    hub.online.add((node["workspaceId"], node["id"]))
    set_dispatch_enabled(monkeypatch, False)
    run = create_run(postgres_client, owner, [task_for(node["id"])])
    set_dispatch_enabled(monkeypatch, True)
    engine = create_engine(postgres_sessions.kw["bind"].url)
    worker = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    try:
        with workspace_scope(run["workspaceId"]), postgres_sessions.begin() as db:
            stored = get_run(db, run["workspaceId"], run["id"])
            assert len(asyncio.run(dispatch_ready_tasks(db, stored, hub=hub))) == 1
            assert dispatch_again(worker, run, hub) == []
    finally:
        engine.dispose()
    assert len(hub.calls) == 1


def test_postgres_report_waits_for_the_rpc_transaction(postgres_client, postgres_sessions, hub, monkeypatch):
    owner = register(postgres_client, "orch_early_report_pg")
    node, headers = _register_node(postgres_client, owner)
    hub.online.add((node["workspaceId"], node["id"]))
    set_dispatch_enabled(monkeypatch, False)
    run = create_run(postgres_client, owner, [task_for(node["id"])])
    set_dispatch_enabled(monkeypatch, True)
    report_engine = postgres_sessions.kw["bind"]
    dispatch_engine = create_engine(report_engine.url)
    worker = sessionmaker(dispatch_engine, autoflush=False, expire_on_commit=False)
    waiting = Event()

    def before_execute(_conn, _cursor, statement, _params, _context, _many):
        if "pg_advisory_xact_lock" in statement:
            waiting.set()

    event.listen(report_engine, "before_cursor_execute", before_execute)
    try:
        with ThreadPoolExecutor() as pool:
            with workspace_scope(run["workspaceId"]), worker.begin() as db:
                stored = get_run(db, run["workspaceId"], run["id"])
                dispatch_id, = asyncio.run(dispatch_ready_tasks(db, stored, hub=hub))
                pending = pool.submit(report, postgres_client, headers, dispatch_id)
                assert waiting.wait(timeout=5)
            response = pending.result(timeout=5)
        assert response.status_code == 200 and response.json() == {"changed": True}
        assert tree(postgres_client, owner, run)["run"]["status"] == "succeeded"
    finally:
        event.remove(report_engine, "before_cursor_execute", before_execute)
        dispatch_engine.dispose()


def test_postgres_persists_worktree_receipt_before_prompt_claim(postgres_client, hub, monkeypatch):
    owner = register(postgres_client, "orch_worktree_receipt_pg")
    node, headers = _register_node(postgres_client, owner)
    hub.online.add((node["workspaceId"], node["id"]))
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])
    task = task_for(node["id"], isolation="worktree")
    task["baseSha"] = BASE_SHA
    task["payload"]["cwd"] = "/work"
    run = create_run(postgres_client, owner, [task])

    def read_receipt():
        stored, = tree(postgres_client, owner, run)["tasks"]
        receipt, = stored["dispatches"]
        return receipt

    receipt = read_receipt()
    path = f"/work/.git/studiolo-orch/{receipt['id']}"
    assert receipt["status"] == "leased"
    assert (receipt["cwd"], receipt["worktreePath"], receipt["baseSha"]) == (path, path, BASE_SHA)
    assert start(postgres_client, headers, receipt["id"]).json() == {"started": True}
    assert start(postgres_client, headers, receipt["id"]).json() == {"started": False}
    assert read_receipt()["status"] == "running"
    assert report(postgres_client, headers, receipt["id"]).json() == {"changed": True}
    final = read_receipt()
    assert final["status"] == "succeeded"
    assert (final["cwd"], final["worktreePath"], final["baseSha"]) == (path, path, BASE_SHA)
    assert len(hub.calls) == 1
