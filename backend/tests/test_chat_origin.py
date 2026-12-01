import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from app.fleet.chat_history import list_sessions
from app.models import AgentNode, ChatSession, ChatTurn, User, Workspace, utcnow
from helpers import BACKEND_ROOT
from test_chat_ingest import INGEST, batch, database, node  # noqa: F401


DISPATCH_ID = "8ec879da-0c05-4f95-bbf7-18bcd86fa950"


def _ingest(client, auth, payload):
    response = client.post(INGEST, headers=auth, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def orch_batch(batch):
    return {**batch, "session": {**batch["session"], "dispatchId": DISPATCH_ID}}


def test_ingest_marks_session_and_turn(client, node, database, orch_batch):
    _, auth = node
    result = _ingest(client, auth, orch_batch)
    assert (result["accepted"], result["duplicates"]) == (4, 0)
    with database() as db:
        session = db.get(ChatSession, result["sessionId"])
        assert (session.kind, session.origin_dispatch_id) == ("orch", DISPATCH_ID)
        assert db.scalars(select(ChatTurn)).one().dispatch_id == DISPATCH_ID


@pytest.mark.parametrize("dispatch_fields", [{}, {"dispatchId": None}, {"dispatchId": ""}])
def test_ingest_without_dispatch_defaults_to_chat(client, node, database, batch, dispatch_fields):
    _, auth = node
    batch["session"].update(dispatch_fields)
    result = _ingest(client, auth, batch)
    with database() as db:
        session = db.get(ChatSession, result["sessionId"])
        assert (session.kind, session.origin_dispatch_id) == ("chat", None)
        assert db.scalars(select(ChatTurn)).one().dispatch_id is None


def test_unmarked_replay_keeps_orch_origin_and_new_turns_inherit_it(client, node, database, batch, orch_batch):
    _, auth = node
    first = _ingest(client, auth, orch_batch)
    replay = _ingest(client, auth, batch)
    assert replay == {**first, "accepted": 0, "duplicates": 4}

    next_turn = {**batch["turns"][0], "turnId": "turn-2", "nodeSeq": 1235}
    result = _ingest(client, auth, {
        "session": {**batch["session"], "headNodeSeq": 1235}, "turns": [next_turn],
    })
    assert (result["accepted"], result["duplicates"]) == (1, 0)
    with database() as db:
        session = db.get(ChatSession, first["sessionId"])
        assert (session.kind, session.origin_dispatch_id) == ("orch", DISPATCH_ID)
        turns = db.execute(select(ChatTurn.turn_id, ChatTurn.dispatch_id)).all()
        assert dict(turns) == {"turn-1": DISPATCH_ID, "turn-2": DISPATCH_ID}


def test_late_dispatch_fills_replayed_turn_without_replacing_existing_dispatch(client, node, database, batch):
    _, auth = node
    batch["turns"].append({**batch["turns"][0], "turnId": "turn-2", "nodeSeq": 1233})
    first = _ingest(client, auth, batch)
    other_dispatch = "ba111f34-b61a-4609-9e6b-82528a88afd3"
    with database() as db:
        turn = db.scalars(select(ChatTurn).where(ChatTurn.turn_id == "turn-2")).one()
        turn.dispatch_id = other_dispatch
        db.commit()

    replay = _ingest(client, auth, {**batch, "session": {**batch["session"], "dispatchId": DISPATCH_ID}})
    assert replay == {**first, "accepted": 0, "duplicates": 5}
    with database() as db:
        session = db.get(ChatSession, first["sessionId"])
        assert (session.kind, session.origin_dispatch_id) == ("orch", DISPATCH_ID)
        turns = db.execute(select(ChatTurn.turn_id, ChatTurn.dispatch_id)).all()
        assert dict(turns) == {"turn-1": DISPATCH_ID, "turn-2": other_dispatch}


@pytest.fixture
def mixed_sessions(client, node, batch, orch_batch):
    info, auth = node
    _ingest(client, auth, orch_batch)
    _ingest(client, auth, {"session": {**batch["session"], "externalSessionId": "regular-chat"}})
    return info["id"]


def test_list_sessions_hides_orch_by_default(database, mixed_sessions):
    with database() as db:
        agent = db.get(AgentNode, mixed_sessions)
        assert [item["sessionId"] for item in list_sessions(db, agent)] == ["regular-chat"]
        assert {item["sessionId"] for item in list_sessions(db, agent, include_orch=True)} == {
            "regular-chat", "local-1",
        }


def test_websocket_session_list_fallback_reads_boolean_flag(client, users, mixed_sessions):
    with client.websocket_connect("/ws/fleet/client", headers=users[0]) as ws:
        assert ws.receive_json()["type"] == "FleetSnapshot"
        request = {"type": "sessions.list", "nodeId": mixed_sessions, "provider": "hermes"}
        for flags, expected in [
            ({}, {"regular-chat"}),
            ({"includeOrch": False}, {"regular-chat"}),
            ({"includeOrch": "true"}, {"regular-chat"}),
            ({"includeOrch": True}, {"regular-chat", "local-1"}),
        ]:
            ws.send_json({**request, **flags})
            reply = ws.receive_json()
            assert (reply["type"], reply["historySource"]) == ("SessionsSnapshot", "core")
            assert {item["sessionId"] for item in reply["sessions"]} == expected


def test_orch_snapshot_and_history_remain_readable_by_id(client, users, mixed_sessions, batch):
    path = f"/api/v1/fleet/nodes/{mixed_sessions}/session"
    target = {"sessionId": batch["session"]["externalSessionId"], "provider": "hermes"}
    owner = users[0]
    for endpoint, params in [("snapshot", {}), ("older", {"beforeCursor": "c1:1232"})]:
        response = client.post(f"{path}/{endpoint}", headers=owner, json={**target, **params})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["historySource"] == "core"
        assert [msg["id"] for msg in result["messages"]] == ["message-1"]


def test_sqlite_origin_migration_preserves_history(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'chat_origin.db'}"
    monkeypatch.setattr("app.database.DATABASE_URL", url)
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    previous = "0026_orch_foundation"
    revision = "0027_chat_session_origin"
    command.upgrade(config, previous)
    engine = create_engine(url)
    try:
        legacy = Table("chat_sessions", MetaData(), autoload_with=engine)
        turn = ChatTurn.__table__
        now = utcnow()
        with engine.begin() as conn:
            user_id = conn.execute(User.__table__.insert().values(
                username="legacy", email="legacy@example.test", password_hash="unused",
            )).inserted_primary_key[0]
            conn.execute(Workspace.__table__.insert().values(
                id="workspace", owner_user_id=user_id, name="Legacy", kind="personal",
            ))
            conn.execute(legacy.insert().values(
                id="legacy", workspace_id="workspace", node_id="node", provider="hermes",
                external_session_id="local-1", status="active", head_epoch="epoch", head_node_seq=1,
                created_at=now, updated_at=now,
            ))
            conn.execute(turn.insert().values(
                id="turn", workspace_id="workspace", session_id="legacy", turn_id="turn-1",
                source="prompt", status="completed", started_at=now, node_epoch="epoch", node_seq=1,
            ))

        command.upgrade(config, revision)
        indexes = {index["name"]: index["column_names"] for index in inspect(engine).get_indexes("chat_sessions")}
        assert indexes["ix_chat_sessions_workspace_kind"] == ["workspace_id", "kind"]
        session = ChatSession.__table__
        with engine.begin() as conn:
            assert conn.execute(select(session.c.kind, session.c.origin_dispatch_id)).one() == ("chat", None)
            conn.execute(session.update().values(kind="orch", origin_dispatch_id=DISPATCH_ID))
            with pytest.raises(IntegrityError, match="ck_chat_sessions_kind"):
                conn.execute(session.update().values(kind="invalid"))

        command.downgrade(config, previous)
        assert {col["name"] for col in inspect(engine).get_columns("chat_sessions")} == set(legacy.c.keys())
        assert {index["name"] for index in inspect(engine).get_indexes("chat_sessions")} == (
            indexes.keys() - {"ix_chat_sessions_workspace_kind"}
        )
        with engine.connect() as conn:
            assert conn.scalar(select(legacy.c.id)) == "legacy"
            assert conn.scalar(select(turn.c.session_id)) == "legacy"
    finally:
        engine.dispose()
