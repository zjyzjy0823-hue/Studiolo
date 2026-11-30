import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from agent_node.adapters.mock import MockAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon, SessionStream
from agent_node.session_events import EventStore


async def emit_turn(*, session_id, request_id, emit, **kwargs):
    scope = {"sessionId": session_id, "runId": f"run-{request_id}"}
    await emit({"type": "Accepted", **scope})
    await emit({"type": "TextDelta", **scope, "text": "hello"})
    await emit({"type": "Completed", **scope})


@pytest.fixture
def make_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")
    daemons = []

    def make():
        config = NodeConfig("http://127.0.0.1:8000", "local-test", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        adapter = MockAdapter((tmp_path,))
        adapter.send_prompt = AsyncMock(side_effect=emit_turn)
        daemon = AgentNodeDaemon(config, adapters={"mock": adapter}, staging_dir=tmp_path)
        daemons.append(daemon)
        return daemon, adapter

    yield make

    for daemon in daemons:
        if daemon._session_event_log is not None:
            daemon._session_event_log.store.close()


def prompt(command_id="first", session_id="session"):
    return {"type": "prompt.send", "provider": "mock", "sessionId": session_id,
            "text": "hello", "commandId": command_id, "requestId": command_id}


async def send(daemon, command):
    ws = AsyncMock()
    await daemon.handle_command(ws, command)
    return [json.loads(call.args[0]) for call in ws.send.await_args_list]


def test_epoch_is_stable_across_store_instances(tmp_path):
    path = tmp_path / "events.db"
    with EventStore(path) as first, EventStore(path) as second:
        epoch = first.epoch()
        assert UUID(epoch).hex == epoch
        assert second.epoch() == epoch
    with EventStore(path) as reopened:
        assert reopened.epoch() == epoch


def test_epoch_has_one_value_when_connections_initialize_concurrently(tmp_path):
    path = tmp_path / "events.db"
    start = Barrier(4)

    def read_epoch(_):
        with EventStore(path) as store:
            start.wait(timeout=5)
            return store.epoch()

    with ThreadPoolExecutor(max_workers=4) as pool:
        epochs = list(pool.map(read_epoch, range(4)))
    assert len(set(epochs)) == 1


def test_epoch_is_committed_and_reopen_does_not_generate_uuid(tmp_path, monkeypatch):
    path = tmp_path / "events.db"
    with EventStore(path) as store:
        epoch = store.epoch()
        with closing(sqlite3.connect(path)) as db:
            value, updated_at = db.execute(
                "SELECT value, updated_at FROM node_meta WHERE key = 'session_epoch'",
            ).fetchone()
        assert value == epoch
        assert updated_at > 0

    generate = Mock(side_effect=AssertionError("persisted epoch must be reused"))
    monkeypatch.setattr("agent_node.session_events.uuid4", generate)
    with EventStore(path) as reopened:
        assert reopened.epoch() == epoch
    generate.assert_not_called()


def test_epoch_changes_when_database_is_recreated(tmp_path):
    path = tmp_path / "events.db"
    with EventStore(path) as original:
        epoch = original.epoch()
    path.unlink()
    with EventStore(path) as rebuilt:
        assert rebuilt.epoch() != epoch


def test_bump_epoch_persists_a_new_epoch_and_logs_reason(tmp_path, caplog):
    path = tmp_path / "events.db"
    with EventStore(path) as store:
        previous = store.epoch()
        epoch = store.bump_epoch("hard truncation")
        assert UUID(epoch).hex == epoch
        assert epoch != previous
        assert store.epoch() == epoch
    with EventStore(path) as reopened:
        assert reopened.epoch() == epoch
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "Session event log epoch changed: hard truncation"),
    ]


def test_prompt_stream_starts_after_max_stored_seq(make_daemon):
    daemon, _ = make_daemon()
    store = daemon._session_event_log.store
    epoch = store.epoch()
    for seq in range(1, 4):
        assert store.append({
            "sessionId": "session", "epoch": epoch, "seq": seq, "turnId": None,
            "participantId": "mock", "type": "notice", "at": seq, "payload": {"text": "stored"},
        })
    assert store.max_seq("session", epoch) == 3

    frames = asyncio.run(send(daemon, prompt()))
    assert [frame["seq"] for frame in frames] == [4, 5, 6]
    assert all(frame["epoch"] == epoch for frame in frames)


def test_stream_frame_has_both_sequence_and_epoch_aliases():
    stream = SessionStream(epoch="persisted", sequence=3)
    frame = stream.append({"type": "TextDelta", "seq": 0, "epoch": "old"})
    assert frame == {
        "type": "TextDelta", "epoch": "persisted", "seq": 4, "sequence": 4, "streamId": "persisted",
    }


@pytest.mark.parametrize("recover", ["restart", "eviction"])
def test_stream_continues_after_restart_or_eviction(make_daemon, recover):
    async def run():
        daemon, _ = make_daemon()
        first = await send(daemon, prompt())
        epoch, last_seq = first[-1]["epoch"], first[-1]["seq"]
        store = daemon._session_event_log.store
        assert store.events_since("session", epoch, 0)[-1]["seq"] != last_seq
        assert store.max_seq("session", epoch) == last_seq
        if recover == "restart":
            store.close()
            daemon, _ = make_daemon()
        else:
            for i in range(16):
                await send(daemon, prompt(f"other-{i}", f"session-{i}"))
        assert ("mock", "session") not in daemon._session_streams

        subscribe = {"type": "session.subscribe", "provider": "mock", "sessionId": "session",
                     "streamId": epoch, "afterSequence": last_seq}
        [replay] = await send(daemon, subscribe)
        assert (replay["streamId"], replay["lastSeq"], replay["snapshotRequired"]) == (epoch, last_seq, False)
        [behind] = await send(daemon, {**subscribe, "afterSequence": last_seq - 1})
        assert behind["snapshotRequired"] is True

        second = await send(daemon, prompt("second"))
        assert [frame["seq"] for frame in second] == list(range(last_seq + 1, last_seq + 4))
        assert all(frame["epoch"] == frame["streamId"] == epoch for frame in second)

    asyncio.run(run())


def test_disabled_event_store_uses_an_in_memory_uuid(make_daemon, monkeypatch, caplog):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "0")
    daemon, _ = make_daemon()
    assert daemon._session_event_log is None
    with caplog.at_level("INFO", logger="agent_node.daemon"):
        first = asyncio.run(send(daemon, prompt()))
        second = asyncio.run(send(daemon, prompt("second")))
    epoch = first[0]["epoch"]
    assert UUID(epoch).hex == epoch
    assert [frame["seq"] for frame in first + second] == list(range(1, 7))
    assert all(frame["streamId"] == frame["epoch"] == epoch for frame in first + second)
    assert any("using an in-memory stream" in record.message for record in caplog.records)


@pytest.mark.parametrize("method", ["prompt.send", "handoff.send"])
def test_busy_without_steer_does_not_claim_command(make_daemon, method):
    async def run():
        daemon, adapter = make_daemon()
        key = ("mock", "session")
        daemon._active_runs.add(key)
        command = {**prompt(), "type": method}
        for _ in range(2):
            [reply] = await send(daemon, command)
            assert (reply["type"], reply["message"]) == ("Failed", "当前会话已有任务运行中")
        adapter.send_prompt.assert_not_awaited()

        daemon._active_runs.remove(key)
        replies = await send(daemon, command)
        assert [reply["type"] for reply in replies] == ["Accepted", "TextDelta", "Completed"]

    asyncio.run(run())


def test_successful_steer_keeps_claim(make_daemon):
    async def run():
        daemon, adapter = make_daemon()
        adapter.steer = AsyncMock(return_value=True)
        daemon._active_runs.add(("mock", "session"))
        [first] = await send(daemon, prompt())
        [second] = await send(daemon, prompt())
        assert (first["type"], second["type"]) == ("SteerAccepted", "DuplicateIgnored")
        adapter.steer.assert_awaited_once_with(session_id="session", text="hello")
        adapter.send_prompt.assert_not_awaited()

    asyncio.run(run())


def test_checkpoint_error_releases_claim(make_daemon, monkeypatch):
    async def run():
        daemon, adapter = make_daemon()
        checkpoint = Mock(side_effect=[RuntimeError("checkpoint unavailable"), None])
        monkeypatch.setattr("agent_node.daemon.create_git_checkpoint", checkpoint)
        [failed] = await send(daemon, prompt())
        assert (failed["type"], failed["message"]) == ("Failed", "checkpoint unavailable")
        adapter.send_prompt.assert_not_awaited()
        assert (await send(daemon, prompt()))[0]["type"] == "Accepted"
        assert checkpoint.call_count == 2

    asyncio.run(run())


def test_send_error_before_run_releases_claim(make_daemon):
    async def run():
        daemon, adapter = make_daemon()
        adapter.send_prompt.side_effect = RuntimeError("provider unavailable")
        [failed] = await send(daemon, prompt())
        assert (failed["type"], failed["message"]) == ("Failed", "provider unavailable")
        adapter.send_prompt.side_effect = emit_turn
        assert (await send(daemon, prompt()))[0]["type"] == "Accepted"
        assert adapter.send_prompt.await_count == 2

    asyncio.run(run())


def test_send_error_after_run_keeps_claim(make_daemon):
    async def fail_after_start(*, session_id, emit, **kwargs):
        await emit({"type": "Accepted", "sessionId": session_id, "runId": "active"})
        raise RuntimeError("provider disconnected")

    async def run():
        daemon, adapter = make_daemon()
        adapter.send_prompt.side_effect = fail_after_start
        replies = await send(daemon, prompt())
        assert [reply["type"] for reply in replies] == ["Accepted", "Failed"]
        [duplicate] = await send(daemon, prompt())
        assert duplicate["type"] == "DuplicateIgnored"
        adapter.send_prompt.assert_awaited_once()

    asyncio.run(run())
