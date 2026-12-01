from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from app.fleet.chat_history import find_session, list_sessions, page_history
from app.fleet.hub import ConnectedNode, fleet_hub
from app.models import AgentNode
from app.tenancy import current_workspace
from test_chat_ingest import INGEST, _register_node, batch, database, node  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401


NODES = "/api/v1/fleet/nodes"
SESSION = "local-1"


def _ingest(client, auth, payload):
    response = client.post(INGEST, headers=auth, json=payload)
    assert response.status_code == 200, response.text


def _post_session(client, owner, node_id, endpoint, **params):
    response = client.post(f"{NODES}/{node_id}/session/{endpoint}", headers=owner, json={"sessionId": SESSION, **params})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


@pytest.fixture
def recorded(client, node, batch):
    info, auth = node
    user_message = {"messageKey": "prompt-1", "turnId": "turn-0", "role": "user", "text": "Hello", "nodeSeq": 1230}
    _ingest(client, auth, {**batch, "messages": [user_message, *batch["messages"]]})
    return info["id"]


def test_empty_history(client, node, users, batch):
    info, auth = node
    _ingest(client, auth, {"session": batch["session"]})
    assert _post_session(client, users[0], info["id"], "snapshot") == {
        "messages": [], "hasMoreBefore": False, "beforeCursor": None, "historySource": "core",
        "running": False, "runId": None, "todos": None,
    }


def test_history_pages_backwards_without_overlap(client, node, batch, database):
    info, auth = node
    messages = [{"messageKey": f"m-{seq}", "role": "user", "nodeSeq": seq} for seq in range(30, 0, -1)]
    _ingest(client, auth, {"session": batch["session"], "messages": messages})
    with database() as db:
        session = find_session(db, db.get(AgentNode, info["id"]), SESSION, "hermes")
        cursor = None
        for start, stop, expected in [(21, 31, "c1:21"), (11, 21, "c1:11"), (1, 11, None)]:
            history = page_history(db, session, limit=10, before_cursor=cursor)
            assert [message["nodeSeq"] for message in history["messages"]] == list(range(start, stop))
            assert history["beforeCursor"] == expected
            assert history["hasMoreBefore"] is (expected is not None)
            cursor = history["beforeCursor"]


@pytest.mark.parametrize(("limit", "count"), [(None, 50), (0, 1), (500, 200)])
def test_history_limit(client, node, batch, database, limit, count):
    info, auth = node
    for start, stop in [(1, 201), (201, 211)]:
        messages = [{"messageKey": f"m-{seq}", "role": "user", "nodeSeq": seq} for seq in range(start, stop)]
        _ingest(client, auth, {"session": batch["session"], "messages": messages})
    with database() as db:
        session = find_session(db, db.get(AgentNode, info["id"]), SESSION, "hermes")
        history = page_history(db, session, limit=limit)
    assert len(history["messages"]) == count
    assert history["beforeCursor"] == f"c1:{211 - count}"


@pytest.mark.parametrize("cursor", ["node:opaque-hash", "c1:", "c1:-3", "c1:9223372036854775808"])
def test_unusable_cursor_expires(client, users, recorded, cursor):
    assert _post_session(client, users[0], recorded, "older", beforeCursor=cursor) == {
        "messages": [], "hasMoreBefore": False, "beforeCursor": None, "cursorExpired": True, "historySource": "core",
    }


def test_snapshot_and_older_map_tools_and_attachments(client, users, recorded):
    owner = users[0]
    snapshot = _post_session(client, owner, recorded, "snapshot", provider="hermes")
    prompt, answer = snapshot["messages"]
    assert prompt["toolCalls"] == prompt["attachments"] == []
    assert answer == {
        "id": "message-1", "role": "assistant", "text": "Answer", "thought": "Analysis",
        "toolCalls": [{"callId": "call-1", "name": "execute_code", "status": "completed", "input": {"code": "1 + 1"},
                       "outputPreview": "2", "durationMs": 1200}],
        "attachments": [{"name": "notes.txt"}], "turnId": "turn-1", "nodeSeq": 1231,
    }
    assert _post_session(client, owner, recorded, "older", beforeCursor="c1:1231") == {
        "messages": [prompt], "hasMoreBefore": False, "beforeCursor": None, "historySource": "core",
    }


def test_list_sessions_orders_recent_turns_and_scopes_reads(client, users, node, batch, database):
    info, auth = node
    header = batch["session"]
    _, another_node = _register_node(client, users[0])
    for token, sid, last_turn in [
        (auth, "missing", None), (auth, "earlier", 1700000000000),
        (auth, "latest", 1796102349145), (another_node, "elsewhere", 1796102349146),
    ]:
        _ingest(client, token, {"session": {**header, "externalSessionId": sid, "lastTurnAt": last_turn}})

    with database() as db:
        agent = db.get(AgentNode, info["id"])
        assert db.in_transaction()

        @event.listens_for(db, "do_orm_execute")
        def assert_scope(execute_state):
            assert execute_state.is_select
            assert current_workspace.get() == info["workspaceId"]

        sessions = list_sessions(db, agent)
        session = find_session(db, agent, "latest", "hermes")
        assert page_history(db, session)["messages"] == []
        assert current_workspace.get() is None
    assert [session["sessionId"] for session in sessions] == ["latest", "earlier", "missing"]
    assert sessions[0] == {
        "provider": "hermes", "sessionId": "latest", "title": "Example", "cwd": "/work",
        "updatedAt": "2026-12-01T05:19:09.145000+00:00", "running": False, "pending": 0,
    }


def test_explicit_core_bypasses_online_node_for_rest_and_ws(client, users, recorded, monkeypatch):
    owner = users[0]
    node_send = AsyncMock()

    async def online(workspace_id, node_id):
        return ConnectedNode(node_id=node_id, workspace_id=workspace_id, user_id=1, name="Online", platform="linux",
                             websocket=node_send)

    rpc = AsyncMock()
    monkeypatch.setattr(fleet_hub, "get_online_node", online)
    monkeypatch.setattr(fleet_hub, "call_node_rpc", rpc)
    assert _post_session(client, owner, recorded, "snapshot", source="core")["historySource"] == "core"
    assert _post_session(client, owner, recorded, "older", beforeCursor="c1:1231", source="core")["historySource"] == "core"
    with client.websocket_connect("/ws/fleet/client", headers=owner) as ws:
        assert ws.receive_json()["type"] == "FleetSnapshot"
        for cmd, reply in [("session.history", "SessionHistory"), ("sessions.list", "SessionsSnapshot")]:
            ws.send_json({"type": cmd, "nodeId": recorded, "sessionId": SESSION, "provider": "hermes", "source": "core"})
            result = ws.receive_json()
            assert (result["type"], result["historySource"]) == (reply, "core")
    node_send.send_json.assert_not_awaited()
    rpc.assert_not_awaited()


def test_offline_ws_preserves_legacy_history_and_list_keys(client, users, recorded):
    with client.websocket_connect("/ws/fleet/client", headers=users[0]) as ws:
        assert ws.receive_json()["type"] == "FleetSnapshot"
        target = {"nodeId": recorded, "provider": "hermes"}
        ws.send_json({"type": "sessions.list", "requestId": "list", **target})
        sessions = ws.receive_json()
        assert sessions.pop("historySource") == "core"
        assert {k: v for k, v in sessions.items() if k != "sessions"} == {
            "type": "SessionsSnapshot", "requestId": "list", **target,
        }
        assert [session["sessionId"] for session in sessions["sessions"]] == [SESSION]

        cmd = {"type": "session.history", "sessionId": SESSION, "pagination": True, "limit": 1, **target}
        ws.send_json({**cmd, "requestId": "latest"})
        latest = ws.receive_json()
        assert latest.pop("historySource") == "core"
        assert {k: v for k, v in latest.items() if k != "messages"} == {
            "type": "SessionHistory", "requestId": "latest", "sessionId": SESSION, **target,
            "hasMoreBefore": True, "beforeCursor": None, "historyCursor": "c1:1231",
        }
        assert [row["id"] for row in latest["messages"]] == ["message-1"]

        ws.send_json({**cmd, "requestId": "earlier", "beforeCursor": latest["historyCursor"]})
        earlier = ws.receive_json()
        assert earlier["requestId"] == "earlier"
        assert earlier["historySource"] == "core"
        assert earlier["beforeCursor"] == latest["historyCursor"]
        assert earlier["historyCursor"] is None and earlier["hasMoreBefore"] is False
        assert [row["id"] for row in earlier["messages"]] == ["prompt-1"]


def test_offline_archive_respects_node_ownership(client, users, recorded):
    stranger = users[1]
    response = client.post(f"{NODES}/{recorded}/session/snapshot", headers=stranger, json={"sessionId": SESSION})
    assert response.status_code == 404
    with client.websocket_connect("/ws/fleet/client", headers=stranger) as ws:
        assert ws.receive_json()["type"] == "FleetSnapshot"
        ws.send_json({"type": "session.history", "nodeId": recorded, "sessionId": SESSION, "source": "core"})
        assert ws.receive_json()["code"] == "node_offline"


def test_online_rest_timeout_remains_an_rpc_error(client, users, recorded, monkeypatch):
    reply = {"ok": False, "code": "rpc_timeout", "error": "Remote node did not respond in time"}
    rpc = AsyncMock(return_value=reply)
    monkeypatch.setattr(fleet_hub, "get_online_node", AsyncMock(return_value=object()))
    monkeypatch.setattr(fleet_hub, "call_node_rpc", rpc)
    assert _post_session(client, users[0], recorded, "older", beforeCursor="node-cursor") == reply
    assert rpc.await_args.args[1:] == (recorded, {
        "type": "session.older", "sessionId": SESSION, "beforeCursor": "node-cursor", "limit": 120,
    })
    assert rpc.await_args.kwargs == {"timeout": 45}


def test_online_ws_history_and_list_are_relayed_unchanged(client, users, node, recorded):
    _, auth = node
    with (
        client.websocket_connect("/ws/fleet/node", headers=auth) as online_node,
        client.websocket_connect("/ws/fleet/client", headers=users[0]) as ws,
    ):
        assert online_node.receive_json()["type"] == "NodeReady"
        assert ws.receive_json()["type"] == "FleetSnapshot"
        for command, reply in [
            ("session.history", {"type": "SessionHistory", "sessionId": SESSION, "messages": [], "beforeCursor": "opaque"}),
            ("sessions.list", {"type": "SessionsSnapshot", "sessions": [{"sessionId": "from-node"}]}),
        ]:
            request = {"type": command, "nodeId": recorded, "provider": "hermes", "requestId": command, "limit": 3}
            ws.send_json(request)
            forwarded = online_node.receive_json()
            connection = forwarded.pop("_clientConnId")
            assert forwarded == request
            payload = {**reply, "provider": "hermes", "requestId": command}
            online_node.send_json({**payload, "_clientConnId": connection})
            assert ws.receive_json() == {**payload, "nodeId": recorded}


def test_postgres_history_after_auth_begins_transaction(postgres_client, batch):
    response = postgres_client.post("/api/v1/auth/register", json={"username": "archive_owner", "password": "password123"})
    assert response.status_code == 201, response.text
    owner = {"Authorization": f"Bearer {response.json()['access_token']}"}
    info, auth = _register_node(postgres_client, owner)
    _ingest(postgres_client, auth, batch)
    snapshot = _post_session(postgres_client, owner, info["id"], "snapshot")
    assert snapshot["messages"][0]["toolCalls"][0]["callId"] == "call-1"
    with postgres_client.websocket_connect("/ws/fleet/client", headers=owner) as ws:
        assert ws.receive_json()["type"] == "FleetSnapshot"
        ws.send_json({"type": "sessions.list", "nodeId": info["id"], "provider": "hermes"})
        assert ws.receive_json()["sessions"][0]["sessionId"] == SESSION
