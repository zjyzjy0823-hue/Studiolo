"""D05: recover exactly one registered attempt, without dispatch or control."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.dev_workspaces import routes
from app.dev_workspaces.models import DevWorkspace
from app.fleet.hub import ConnectedNode, FleetRelayHub
from app.orch.models import OrchDispatch
from app.tenancy import workspace_scope
from test_chat_ingest import INGEST, _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import create, orch_client, owner, register, sessions  # noqa: F401
from test_orch_dispatch import BASE_SHA, hub, node  # noqa: F401
from test_orch_outbox import command, outbox, prepare  # noqa: F401
from test_orch_workspace_binding import DEV, binding_reply, registry, task_input


def prepare_session(api, account, node_id, hub, sessions):
    workspace = registry(api, account, node_id)
    run = create(api, account, [task_input(node_id, workspace)]).json()
    hub.reply = binding_reply
    assert prepare(sessions, hub) == 1
    op = command(sessions, run)
    route = f"{DEV}/workspaces/{workspace['id']}"
    return workspace, op, route, f"{route}/sessions/{op['id']}"


class RecoveryRelay:
    def __init__(self):
        self.connection = object()
        self.calls = []
        self.after_send = None

    async def get_online_node(self, workspace_id, node_id):
        return self.connection

    async def call_node_rpc(self, tenant, node_id, frame, *, timeout, expected_connection):
        assert expected_connection is self.connection
        assert frame["type"] == "orch.session.read" and timeout <= 10
        self.calls.append((tenant, node_id, frame))
        return self.after_send(frame) if self.after_send else self.snapshot(frame)

    def snapshot(self, frame):
        return {"ok": True, "binding": {k: v for k, v in frame.items() if k != "type"},
                "epoch": "epoch-fixture", "lastSeq": 4,
                "messages": [{"role": "assistant", "text": "Node body", "thought": "never expose this"},
                             {"role": "tool", "text": "tool input"}]}


@pytest.fixture
def snapshot_relay(monkeypatch):
    relay = RecoveryRelay()
    monkeypatch.setattr(routes, "fleet_hub", relay)
    return relay


def read(api, owner, path, generation=1, **kwargs):
    return api.post(path + "/read", headers=owner, json={"workspaceGeneration": generation, **kwargs})


def ingest(api, node_headers, dispatch_id):
    response = api.post(INGEST, headers=node_headers, json={
        "session": {"externalSessionId": "local-session", "provider": "hermes", "dispatchId": dispatch_id,
                    "headEpoch": "epoch-a", "headNodeSeq": 8},
        "messages": [{"messageKey": "first", "role": "assistant", "text": "Core retained body", "nodeSeq": 4},
                     {"messageKey": "secret", "role": "tool", "text": "tool body not in excerpts", "nodeSeq": 5}],
    })
    assert response.status_code == 200, response.text


def test_exact_binding_and_no_duplicate_launch(orch_client, owner, node, hub, sessions, outbox, snapshot_relay):
    workspace, op, route, path = prepare_session(orch_client, owner, node[0], hub, sessions)
    ref = orch_client.get(path, headers=owner)
    assert ref.status_code == 200, ref.text
    assert ref.headers["Cache-Control"] == "no-store"
    assert ref.json() == {
        **ref.json(), "nodeId": node[0], "sessionId": "local-session", "attempt": 1, "archiveOnlyReason": None,
        "provider": "hermes", "dispatchId": op["id"], "checkoutId": op["payload"]["checkoutId"], "workspaceGeneration": 1,
    }
    listed = orch_client.get(f"{route}/sessions", headers=owner)
    assert listed.json() == {"items": [ref.json()], "nextCursor": None}
    for _ in range(2):
        reply = read(orch_client, owner, path)
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"session": ref.json(), "source": "node", "reason": None,
                                "epoch": "epoch-fixture", "lastSeq": 4,
                                "messages": [{"role": "assistant", "text": "Node body"}]}
    for tenant, node_id, frame in snapshot_relay.calls:
        assert (tenant, node_id) == (workspace["workspaceId"], node[0])
        assert frame == {"type": "orch.session.read", "operationId": op["id"], "worktreeId": op["id"],
                         "sessionId": "local-session", "provider": "hermes", **{
                             field: op["payload"][field] for field in (
                                 "checkoutId", "devWorkspaceId", "workspaceGeneration", "workspaceRepoKey",
                             )
                         }}
    assert len(snapshot_relay.calls) == 2 and len(hub.calls) == 1
    assert read(orch_client, owner, path, 2).status_code == 409
    assert read(orch_client, owner, path, nodeId=node[0]).status_code == 422
    foreign = register(orch_client, "another_session_owner")
    assert orch_client.get(f"{route}/sessions", headers=foreign).status_code == 404
    assert read(orch_client, foreign, path).status_code == 404
    assert len(snapshot_relay.calls) == 2


@pytest.mark.parametrize("interrupt", ["offline", "replacement", "legacy_reply", "renew_in_flight", "supersede", "wrong_owner"])
def test_never_promote_unverified_or_stale_reply(
    orch_client, owner, node, hub, sessions, outbox, snapshot_relay, interrupt,
):
    workspace, op, route, path = prepare_session(orch_client, owner, node[0], hub, sessions)
    ingest(orch_client, node[1], str(uuid4()) if interrupt == "wrong_owner" else op["id"])

    def reply(frame):
        if interrupt == "replacement":
            snapshot_relay.connection = object()
        elif interrupt == "legacy_reply":
            return {"source": "node", "sessionId": "local-session", "snapshot": {}}
        elif interrupt == "renew_in_flight":
            with workspace_scope(workspace["workspaceId"]), sessions.begin() as db:
                db.get(DevWorkspace, workspace["id"]).generation = 2
        return snapshot_relay.snapshot(frame)

    snapshot_relay.after_send = reply
    if interrupt == "offline":
        snapshot_relay.connection = None
    if interrupt == "supersede":
        with workspace_scope(workspace["workspaceId"]), sessions.begin() as db:
            saved = db.get(OrchDispatch, op["id"])
            db.add(OrchDispatch(id=str(uuid4()), workspace_id=saved.workspace_id, run_id=saved.run_id,
                                task_id=saved.task_id, attempt=2, node_id=saved.node_id, provider=saved.provider,
                                status="queued"))
    response = read(orch_client, owner, path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == ("none" if interrupt == "wrong_owner" else "core")
    assert body["reason"] == {
        "offline": "node_offline", "replacement": "node_connection_changed", "legacy_reply": "node_snapshot_unavailable",
        "renew_in_flight": "old_generation", "supersede": "superseded", "wrong_owner": "identity_conflict",
    }[interrupt]
    assert body["messages"] == ([] if interrupt == "wrong_owner" else [{"role": "assistant", "text": "Core retained body"}])
    assert body["epoch"] is None and body["lastSeq"] is None
    if interrupt in ("offline", "supersede", "wrong_owner"):
        assert snapshot_relay.calls == []
    if interrupt == "replacement":
        snapshot_relay.after_send = None
        assert read(orch_client, owner, path).json()["source"] == "node"


def test_postgres_fresh_scope_after_rpc_and_archived_original(postgres_client, postgres_sessions, hub, outbox, snapshot_relay):
    account = register(postgres_client, "session_pg_owner")
    node_info, node_auth = _register_node(postgres_client, account)
    hub.online.add((node_info["workspaceId"], node_info["id"]))
    workspace, op, route, path = prepare_session(postgres_client, account, node_info["id"], hub, postgres_sessions)
    ingest(postgres_client, node_auth, op["id"])
    # The Postgres test uses a one-connection pool. This write would block if
    # recovery kept its authentication transaction checked out during the RPC.
    def renew_before_reply(frame):
        with workspace_scope(workspace["workspaceId"]), postgres_sessions.begin() as db:
            db.get(DevWorkspace, workspace["id"]).generation = 2
        return snapshot_relay.snapshot(frame)
    snapshot_relay.after_send = renew_before_reply
    result = read(postgres_client, account, path)
    assert result.status_code == 200, result.text
    assert result.json()["source"] == "core" and result.json()["reason"] == "old_generation"
    assert read(postgres_client, account, path).json()["source"] == "core"
    assert len(snapshot_relay.calls) == 1
    other = register(postgres_client, "session_pg_other")
    assert read(postgres_client, other, path).status_code == 404


def test_rpc_owner_is_exact_socket_after_reconnect():
    async def run():
        relay = FleetRelayHub()
        frames = asyncio.Queue()
        original = SimpleNamespace(send_json=frames.put)
        replacement = SimpleNamespace(send_json=frames.put)

        def conn(ws):
            return ConnectedNode("node", "tenant", 1, "host", "linux", ws)
        a, b = conn(original), conn(replacement)
        await relay.register_node(a)
        read_a = asyncio.create_task(relay.call_node_rpc("tenant", "node", {}, expected_connection=a))
        frame = await frames.get()
        assert not await relay.resolve_node_rpc("tenant", "node", frame["_rpcId"], {}, websocket=replacement)
        await relay.register_node(b)
        assert (await read_a)["code"] == "node_disconnected"
        assert not await relay.resolve_node_rpc("tenant", "node", frame["_rpcId"], {}, websocket=original)
        read_b = asyncio.create_task(relay.call_node_rpc("tenant", "node", {}, expected_connection=b))
        frame = await frames.get()
        assert not await relay.resolve_node_rpc("tenant", "node", frame["_rpcId"], {}, websocket=original)
        assert await relay.resolve_node_rpc("tenant", "node", frame["_rpcId"], {"ok": True}, websocket=replacement)
        assert await read_b == {"ok": True}
    asyncio.run(run())
