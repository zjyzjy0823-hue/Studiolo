import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.core_ingest import _build_batches
from agent_node.daemon import AgentNodeDaemon
from agent_node.session_events import EventStore


SESSION = "session-1"
RUN = "12345678-1234-1234-1234-123456789abc"
DISPATCH = "dispatch-1"
PROMPT = "Private prompt body"


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")
    config = NodeConfig(
        "https://core.example", "test-token", (tmp_path,), DirectTransferConfig(enabled=False),
        orch_dispatch_enabled=True,
    )
    adapter = Mock(
        open_session=AsyncMock(return_value={"sessionId": SESSION, "title": "Default title", "cwd": str(tmp_path)}),
        rename_session=AsyncMock(),
        send_prompt=AsyncMock(),
    )
    daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path / "stage")
    yield daemon, adapter, Mock(send=AsyncMock())
    daemon._session_event_log.store.close()


def dispatch(**fields):
    return {
        "type": "orch.dispatch", "requestId": DISPATCH, "_rpcId": "rpc-1",
        "runId": RUN, "taskId": "task-1", "dispatchId": DISPATCH,
        "provider": "codex", "prompt": PROMPT, **fields,
    }


def append_events(store, session_id, epoch, *events, turn_id=None):
    store.append_frame(
        session_id=session_id, epoch=epoch, turn_id=turn_id, participant_id="codex",
        at=1, events=list(events),
    )


@pytest.mark.parametrize(("task_fields", "expected_title", "expected_key"), [
    ({"taskKey": "task", "taskTitle": "生成报告"}, "[orch:12345678/task] 生成报告", "task"),
    ({"taskKey": "task", "taskTitle": "长" * 120}, "[orch:12345678/task] " + "长" * 99, "task"),
    ({}, "[orch:12345678/task-1]", "task-1"),
], ids=["named", "truncated", "current-core-frame"])
def test_new_dispatch_labels_session(node, tmp_path, task_fields, expected_title, expected_key):
    daemon, adapter, ws = node
    asyncio.run(daemon.handle_command(ws, dispatch(**task_fields)))

    adapter.rename_session.assert_awaited_once_with(session_id=SESSION, title=expected_title)
    store = daemon._session_event_log.store
    [created] = store.events_since(SESSION, store.epoch(), 0)
    assert created["type"] == "session.created"
    assert created["payload"] == {
        "provider": "codex", "cwd": str(tmp_path), "title": expected_title,
        "dispatchId": DISPATCH, "runId": RUN, "taskKey": expected_key,
    }
    assert len(created["payload"]["title"]) <= 120
    assert PROMPT not in created["payload"]["title"]


def test_rename_failure_keeps_dispatch_successful(node, caplog):
    daemon, adapter, ws = node
    adapter.rename_session.side_effect = RuntimeError(PROMPT)
    with caplog.at_level(logging.DEBUG, logger="agent_node.daemon"):
        asyncio.run(daemon.handle_command(ws, dispatch(taskKey="task", taskTitle="生成报告")))

    adapter.rename_session.assert_awaited_once()
    adapter.send_prompt.assert_awaited_once()
    reply, opened = [json.loads(call.args[0]) for call in ws.send.await_args_list[:2]]
    assert reply["type"] == "OrchDispatchResult" and reply["ok"] is True
    assert opened["type"] == "SessionOpened" and opened["title"] == "[orch:12345678/task] 生成报告"
    assert ("agent_node.daemon", logging.DEBUG, "Could not rename orchestration session") in caplog.record_tuples
    assert PROMPT not in caplog.text


def test_dispatch_id_from_durable_metadata_is_in_batch(node):
    daemon, _, ws = node
    asyncio.run(daemon.handle_command(ws, dispatch(taskKey="task", taskTitle="生成报告")))
    log = daemon._session_event_log
    log.record({"type": "SessionOpened", "provider": "codex", "sessionId": SESSION, "title": "Default title"})
    epoch = log.epoch
    log.store.close()

    with EventStore(log.store.path) as store:
        append_events(store, SESSION, epoch, ("turn.ended", {"status": "completed"}), turn_id="turn-1")
        [batch] = _build_batches(store, SESSION, epoch)
    header = json.loads(batch.body)["session"]
    assert header["dispatchId"] == DISPATCH
    assert header["title"] == "[orch:12345678/task] 生成报告"
    assert "runId" not in header and "taskKey" not in header


def test_legacy_session_has_no_dispatch_id_in_batch(tmp_path):
    with EventStore(tmp_path / "events.db") as store:
        epoch = store.epoch()
        append_events(store, SESSION, epoch, ("session.created", {"title": "Chat"}))
        append_events(store, SESSION, epoch, ("turn.ended", {"status": "completed"}), turn_id="turn-1")
        [batch] = _build_batches(store, SESSION, epoch)
    header = json.loads(batch.body)["session"]
    assert header["title"] == "Chat"
    assert "dispatchId" not in header


def test_core_upload_scan_only_returns_dirty_sessions(tmp_path):
    with EventStore(tmp_path / "events.db") as store:
        epoch = store.epoch()
        for sid in ("new", "clean", "changed", "deleting"):
            append_events(store, sid, epoch, ("session.created", {}))
        append_events(store, "old", "old-epoch", ("session.created", {}))
        store.save_core_upload_progress("new", "old-epoch", 1, 0, None)
        assert set(store.core_upload_sessions(epoch)) == {"new", "clean", "changed", "deleting"}

        for sid in ("clean", "changed", "deleting"):
            store.save_core_upload_progress(sid, epoch, 1, 0, None)
        assert store.core_upload_sessions(epoch) == ["new"]

        append_events(store, "changed", epoch, ("turn.ended", {"status": "completed"}), turn_id="turn-1")
        store.queue_core_upload_deletion("deleting", "codex")
        store.queue_core_upload_deletion("deletion-without-head", "codex")
        assert sorted(store.core_upload_sessions(epoch)) == ["changed", "deleting", "deletion-without-head", "new"]

        store.finish_core_upload_deletion("deleting", epoch, 1)
        append_events(store, "deleting", epoch, ("session.created", {}))
        assert set(store.core_upload_sessions(epoch)) == {"new", "changed", "deletion-without-head"}
