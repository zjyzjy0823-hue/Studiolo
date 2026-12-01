from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from app import runtime_mode
from app.database import get_db
from app.fleet import chat_ingest
from app.main import app
from app.models import ChatCheckpoint, ChatMessage, ChatSession, ChatSessionTombstone, ChatToolCall, ChatTurn
from helpers import BACKEND_ROOT


INGEST = "/api/v1/fleet/ingest/batch"
TABLES = (ChatSession, ChatTurn, ChatMessage, ChatToolCall, ChatCheckpoint)


def _register_node(client, owner):
    res = client.post("/api/v1/fleet/nodes", headers=owner, json={"name": "Ingest node", "platform": "linux"})
    assert res.status_code == 201, res.text
    return res.json()["node"], {"Authorization": f"Bearer {res.json()['nodeToken']}"}


@pytest.fixture
def node(client, users, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core"))
    return _register_node(client, users[0])


@pytest.fixture
def database(client):
    return contextmanager(app.dependency_overrides[get_db])


@pytest.fixture
def batch():
    return {
        "session": {
            "externalSessionId": "local-1", "provider": "hermes", "title": "Example", "cwd": "/work",
            "headEpoch": "epoch-1", "headNodeSeq": 1234, "lastTurnAt": 1796102349145,
        },
        "turns": [{
            "turnId": "turn-1", "status": "completed", "startedAt": 1796102158475, "endedAt": 1796102349145,
            "usage": {"in": 6096, "out": 3500}, "source": "prompt", "nodeSeq": 1230,
        }],
        "messages": [{
            "messageKey": "message-1", "turnId": "turn-1", "role": "assistant", "text": "Answer",
            "thought": "Analysis", "isPartial": False, "nodeSeq": 1231,
            "attachments": [{"name": "notes.txt"}], "systemEvents": None,
        }],
        "toolCalls": [{
            "callId": "call-1", "turnId": "turn-1", "name": "execute_code", "status": "completed",
            "input": {"code": "1 + 1"}, "outputPreview": "2", "durationMs": 1200, "nodeSeq": 1232,
        }],
        "checkpoints": [{
            "checkpointId": "checkpoint-1", "turnId": "turn-1", "cwd": "/work",
            "beforeTree": "tree-1", "afterTree": "tree-2",
        }],
    }


def _snapshot(database):
    with database() as db:
        return {model: db.execute(select(model.__table__).order_by(model.id)).all() for model in TABLES}


def test_batch_persists_chat_rows(client, node, database, batch):
    info, headers = node
    response = client.post(INGEST, headers=headers, json=batch)
    assert response.status_code == 200, response.text
    result = response.json()
    UUID(result["sessionId"])
    assert result == {"sessionId": result["sessionId"], "ackedSeq": 1234, "accepted": 4, "duplicates": 0, "tombstoned": False}

    with database() as db:
        session, turn, message, call, checkpoint = (db.scalars(select(model)).one() for model in TABLES)
        assert session.workspace_id == info["workspaceId"] and session.node_id == info["id"]
        assert session.id == result["sessionId"]
        assert (session.external_session_id, session.provider, session.title, session.cwd, session.status) == (
            "local-1", "hermes", "Example", "/work", "active",
        )
        assert (session.head_epoch, session.head_node_seq) == ("epoch-1", 1234)
        last_turn = datetime.fromtimestamp(1796102349.145, tz=timezone.utc)
        assert session.last_turn_at.replace(tzinfo=timezone.utc) == last_turn
        for row in (turn, message, call, checkpoint):
            assert (row.workspace_id, row.session_id, row.turn_id) == (info["workspaceId"], session.id, "turn-1")
        assert [(row.node_epoch, row.node_seq) for row in (turn, message, call)] == [
            ("epoch-1", 1230), ("epoch-1", 1231), ("epoch-1", 1232),
        ]
        assert (turn.source, turn.status, turn.usage_json) == ("prompt", "completed", {"in": 6096, "out": 3500})
        assert turn.started_at.replace(tzinfo=timezone.utc) == datetime.fromtimestamp(1796102158.475, tz=timezone.utc)
        assert turn.ended_at.replace(tzinfo=timezone.utc) == last_turn
        assert (message.message_key, message.role, message.text, message.thought) == ("message-1", "assistant", "Answer", "Analysis")
        assert (message.is_partial, message.attachments_json, message.system_events_json) == (False, [{"name": "notes.txt"}], None)
        assert (call.call_id, call.name, call.status, call.input_json) == ("call-1", "execute_code", "completed", {"code": "1 + 1"})
        assert (call.output_preview, call.duration_ms, call.output_blob_id) == ("2", 1200, None)
        assert (checkpoint.checkpoint_id, checkpoint.cwd, checkpoint.before_tree, checkpoint.after_tree) == (
            "checkpoint-1", "/work", "tree-1", "tree-2",
        )


def test_replay_is_idempotent(client, node, database, batch):
    _, headers = node
    first = client.post(INGEST, headers=headers, json=batch)
    assert first.status_code == 200, first.text
    snapshot = _snapshot(database)
    replay = client.post(INGEST, headers=headers, json=batch)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**first.json(), "accepted": 0, "duplicates": 4}
    assert _snapshot(database) == snapshot


def test_tombstone_deletes_history_and_discards_the_entire_replay(client, node, database, batch):
    info, headers = node
    assert client.post(INGEST, headers=headers, json=batch).status_code == 200
    res = client.post(INGEST, headers=headers, json={**batch, "deletedSessionIds": ["local-1", "never-ingested"]})
    assert res.status_code == 200, res.text
    assert res.json()["tombstoned"] is True
    replay = client.post(INGEST, headers=headers, json={**batch, "deletedSessionIds": ["ignored"]})
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"sessionId": None, "ackedSeq": 1234, "accepted": 0, "duplicates": 0, "tombstoned": True}
    assert not any(_snapshot(database).values())
    with database() as db:
        tombstones = db.scalars(select(ChatSessionTombstone)).all()
        assert {row.external_session_id for row in tombstones} == {"local-1", "never-ingested"}
        assert all(row.workspace_id == info["workspaceId"] and row.node_id == row.deleted_by == info["id"] for row in tombstones)


def test_session_head_never_moves_backward(client, node, database, batch):
    _, headers = node
    assert client.post(INGEST, headers=headers, json=batch).status_code == 200
    header = batch["session"]
    for epoch, seq, acked in (("old-epoch", 12, 1234), ("other-epoch", 1234, 1234), ("epoch-2", 1300, 1300)):
        res = client.post(INGEST, headers=headers, json={"session": {**header, "headEpoch": epoch, "headNodeSeq": seq}})
        assert res.status_code == 200, res.text
        assert res.json()["ackedSeq"] == acked
        with database() as db:
            stored = db.scalars(select(ChatSession)).one()
            assert (stored.head_epoch, stored.head_node_seq) == ("epoch-1" if acked == 1234 else "epoch-2", acked)


def test_tenant_scope_comes_from_the_node_token(client, users, node, database, batch):
    info_a, headers_a = node
    info_b, headers_b = _register_node(client, users[1])
    a = client.post(INGEST, headers=headers_a, json=batch)
    assert a.status_code == 200, a.text
    with database() as db:
        for model in TABLES:
            assert db.scalars(select(model).where(model.workspace_id == info_b["workspaceId"])).all() == []
    b = client.post(INGEST, headers=headers_b, json=batch)
    assert b.status_code == 200, b.text
    assert a.json()["sessionId"] != b.json()["sessionId"]
    assert client.post(INGEST, headers=headers_a, json={**batch, "deletedSessionIds": ["local-1"]}).status_code == 200
    with database() as db:
        for model in TABLES:
            assert {row.workspace_id for row in db.scalars(select(model))} == {info_b["workspaceId"]}
        assert db.scalars(select(ChatSessionTombstone)).one().workspace_id == info_a["workspaceId"]


@pytest.mark.parametrize("group", ["turns", "messages", "toolCalls", "checkpoints"])
def test_each_record_list_has_a_200_entry_limit(client, node, database, batch, group):
    _, headers = node
    for item in (batch[group][0], {}):
        batch[group] = [item] * 201
        res = client.post(INGEST, headers=headers, json=batch)
        assert res.status_code == 413, res.text
    assert not any(_snapshot(database).values())


def test_limit_is_per_list_and_repeated_keys_in_a_batch_are_counted(client, node, database, batch):
    _, headers = node
    for group, key in (("turns", "turnId"), ("messages", "messageKey"), ("toolCalls", "callId"), ("checkpoints", "checkpointId")):
        item, = batch[group]
        batch[group] = [{**item, key: str(i)} for i in range(199)]
        batch[group].append(batch[group][0])
    res = client.post(INGEST, headers=headers, json=batch)
    assert res.status_code == 200, res.text
    assert (res.json()["accepted"], res.json()["duplicates"]) == (796, 4)
    assert [len(rows) for rows in _snapshot(database).values()] == [1, 199, 199, 199, 199]


@pytest.mark.parametrize("location", [None, "session", "messages"])
def test_workspace_id_is_rejected(client, node, database, batch, location):
    info, headers = node
    target = batch if location is None else batch["messages"][0] if location == "messages" else batch[location]
    target["workspaceId"] = info["workspaceId"]
    res = client.post(INGEST, headers=headers, json=batch)
    assert res.status_code == 422, res.text
    assert not any(_snapshot(database).values())


def test_newer_child_projection_wins_and_preview_is_truncated_by_utf8_bytes(client, node, database, batch):
    _, headers = node
    initial = client.post(INGEST, headers=headers, json=batch)
    assert initial.status_code == 200, initial.text
    updated_message = {**batch["messages"][0], "nodeSeq": 1233, "text": "Updated"}
    updated_call = {**batch["toolCalls"][0], "nodeSeq": 1234, "outputPreview": "🙂" * 3000}
    update = client.post(INGEST, headers=headers, json={**batch, "messages": [updated_message], "toolCalls": [updated_call]})
    assert update.status_code == 200, update.text
    assert update.json()["accepted"] == 2
    assert client.post(INGEST, headers=headers, json=batch).json()["duplicates"] == 4
    with database() as db:
        assert db.scalars(select(ChatMessage)).one().text == "Updated"
        preview = db.scalars(select(ChatToolCall)).one().output_preview
        assert preview == "🙂" * 2047 + "…"
        assert len(preview.encode("utf-8")) <= 8 * 1024


def test_failure_rolls_back_deletions_and_new_rows(client, node, database, batch, monkeypatch):
    _, headers = node
    assert client.post(INGEST, headers=headers, json=batch).status_code == 200
    snapshot = _snapshot(database)
    monkeypatch.setattr(chat_ingest, "uuid4", lambda: UUID(int=1))
    new_batch = {
        **batch, "session": {**batch["session"], "externalSessionId": "local-2"},
        "deletedSessionIds": ["local-1"],
        "messages": [batch["messages"][0], {**batch["messages"][0], "messageKey": "collision"}],
    }
    with pytest.raises(IntegrityError):
        client.post(INGEST, headers=headers, json=new_batch)
    assert _snapshot(database) == snapshot
    with database() as db:
        assert db.scalars(select(ChatSessionTombstone)).all() == []


def test_ingest_requires_core_mode_and_a_node_token(client, users, node, batch, monkeypatch):
    _, headers = node
    assert client.post(INGEST, headers=users[0], json=batch).status_code == 401
    assert client.post(INGEST, json=batch).status_code == 401
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="local"))
    assert client.post(INGEST, headers=headers, json=batch).status_code == 404


def test_optional_fields_can_be_omitted(client, node, database):
    _, headers = node
    header = {"externalSessionId": "minimal", "provider": "dsh"}
    response = client.post(INGEST, headers=headers, json={"session": header})
    assert response.status_code == 200, response.text
    assert response.json()["ackedSeq"] == 0
    payload = {
        "session": {**header, "headEpoch": "epoch-1", "headNodeSeq": 1},
        "messages": [{"messageKey": "minimal", "role": "user", "nodeSeq": 1}],
    }
    assert client.post(INGEST, headers=headers, json=payload).status_code == 200
    with database() as db:
        session = db.scalars(select(ChatSession)).one()
        assert session.title is None and session.cwd is None and session.last_turn_at is None
        message = db.scalars(select(ChatMessage)).one()
        assert (message.turn_id, message.text, message.thought, message.is_partial) == (None, "", "", False)


def test_chat_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'chat.db'}"
    monkeypatch.setattr("app.database.DATABASE_URL", url)
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    engine = create_engine(url)
    head = "0023_space_sync_candidates"
    command.upgrade(config, head)
    original_tables = set(inspect(engine).get_table_names())
    command.upgrade(config, "0024_chat_core_ingest")
    inspector = inspect(engine)
    assert set(inspector.get_table_names()) - original_tables == {model.__tablename__ for model in (*TABLES, ChatSessionTombstone)}
    assert [(fk["referred_table"], fk["options"].get("ondelete")) for fk in inspector.get_foreign_keys("chat_sessions")] == [
        ("workspaces", "CASCADE"),
    ]
    for model in TABLES[1:]:
        fk, = inspector.get_foreign_keys(model.__tablename__)
        assert (fk["referred_table"], fk["options"].get("ondelete")) == ("chat_sessions", "CASCADE")
    command.downgrade(config, head)
    assert set(inspect(engine).get_table_names()) == original_tables
    engine.dispose()
