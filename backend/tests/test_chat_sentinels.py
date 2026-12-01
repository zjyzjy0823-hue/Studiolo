from sqlalchemy import select

from app.models import ChatMessage, ChatSession
from app.tenancy import workspace_scope
from test_chat_ingest import INGEST, _register_node, batch, database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401


def test_relay_path_writes_no_chat_rows(client, users, database):
    owner, _ = users
    node, headers = _register_node(client, owner)
    with client.websocket_connect("/ws/fleet/node", headers=headers) as node_ws:
        assert node_ws.receive_json()["type"] == "NodeReady"
        with client.websocket_connect("/ws/fleet/client", headers=owner) as ui_ws:
            assert ui_ws.receive_json()["type"] == "FleetSnapshot"

            prompt = {"type": "prompt.send", "nodeId": node["id"], "provider": "codex",
                      "sessionId": "relay-session", "text": "sentinel prompt", "requestId": "relay-turn"}
            ui_ws.send_json(prompt)
            assert node_ws.receive_json()["text"] == prompt["text"]

            for kind in ("TextDelta", "Completed"):
                node_ws.send_json({"type": kind, "sessionId": "relay-session", "requestId": "relay-turn",
                                   "text": "sentinel reply"})
                reply = ui_ws.receive_json()
                assert (reply["type"], reply["text"]) == (kind, "sentinel reply")

    with database() as db:
        assert db.scalars(select(ChatSession.id)).all() == []
        assert db.scalars(select(ChatMessage.id)).all() == []


def test_ingest_rows_are_scoped_and_invisible_without_workspace(postgres_client, postgres_sessions, batch):
    owners = []
    for username in ("sentinel_owner_a", "sentinel_owner_b"):
        registration = postgres_client.post(
            "/api/v1/auth/register", json={"username": username, "password": "password123"},
        )
        assert registration.status_code == 201, registration.text
        owners.append({"Authorization": f"Bearer {registration.json()['access_token']}"})

    node_a, headers_a = _register_node(postgres_client, owners[0])
    node_b, _ = _register_node(postgres_client, owners[1])
    response = postgres_client.post(
        INGEST, headers=headers_a, json={"session": batch["session"], "messages": batch["messages"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == 1

    query = select(ChatMessage.workspace_id, ChatMessage.message_key)
    with postgres_sessions() as db:
        assert db.execute(query).all() == []
    with workspace_scope(node_a["workspaceId"]), postgres_sessions() as db:
        assert db.execute(query).all() == [(node_a["workspaceId"], batch["messages"][0]["messageKey"])]
    with workspace_scope(node_b["workspaceId"]), postgres_sessions() as db:
        assert db.execute(query).all() == []
