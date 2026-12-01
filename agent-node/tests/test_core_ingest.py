import asyncio
import json
import logging
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.config import DirectTransferConfig, NodeConfig, load_node_config
from agent_node.core_ingest import CoreIngestUploader
from agent_node.daemon import AgentNodeDaemon
from agent_node.session_events import EventStore, PromptEvents


SESSION = "session-private-id"
EPOCH = "epoch-1"
CORE = "https://core.example"
TOKEN = "sn_live_test"
AT = 1_796_102_349_145


@pytest.fixture
def store(tmp_path):
    with EventStore(tmp_path / "events.db") as db:
        db.set_epoch(EPOCH)
        yield db


def append(store, events, turn="turn-1"):
    store.append_frame(
        session_id=SESSION, epoch=store.epoch(), turn_id=turn, participant_id="hermes", at=AT, events=events,
    )


def complete(store, turn="turn-1", count=1):
    append(store, [
        ("turn.started", {"startedAt": AT}),
        *(("message.user", {"text": f"message {index}"}) for index in range(count)),
        ("turn.ended", {"status": "completed", "endedAt": AT + 123}),
    ], turn)


def ack(payload):
    return httpx.Response(200, json={"ackedSeq": payload["session"].get("headNodeSeq", 0)})


def waterline(store):
    with sqlite3.connect(store.path) as db:
        return db.execute("SELECT epoch, acked_seq FROM core_upload_state WHERE session_id = ?", (SESSION,)).fetchone()


def uploader(store, handler, **kwargs):
    return CoreIngestUploader(store, CORE, TOKEN, transport=httpx.MockTransport(handler), **kwargs)


def test_config_defaults_and_overrides(tmp_path):
    path = tmp_path / "node.json"
    raw = {"coreUrl": CORE, "nodeToken": TOKEN, "allowedRoots": [str(tmp_path)]}
    path.write_text(json.dumps(raw))
    config = load_node_config(path, environ={})
    assert (config.core_ingest_enabled, config.core_ingest_interval_seconds) == (False, 30)
    path.write_text(json.dumps({**raw, "coreIngestEnabled": True, "coreIngestIntervalSeconds": 60}))
    config = load_node_config(path, environ={})
    assert (config.core_ingest_enabled, config.core_ingest_interval_seconds) == (True, 60)
    config = load_node_config(path, environ={
        "STUDIOLO_CORE_INGEST_ENABLED": "false", "STUDIOLO_CORE_INGEST_INTERVAL_SECONDS": "10",
    })
    assert (config.core_ingest_enabled, config.core_ingest_interval_seconds) == (False, 10)


def test_disabled_starts_no_task_and_sends_no_request(store, tmp_path):
    complete(store)
    requests = []
    ingest = uploader(store, requests.append, enabled=False)

    async def run():
        await ingest.start()
        ingest.notify(SESSION)
        await ingest.upload_session(SESSION)
        await ingest.queue_deletion(SESSION, "hermes")
        await ingest.stop()

    asyncio.run(run())
    assert requests == []
    assert not ingest._wake.is_set()
    assert ingest._task is None
    config = NodeConfig(CORE, TOKEN, (tmp_path,), DirectTransferConfig(enabled=False))
    daemon = AgentNodeDaemon(config, adapters={}, staging_dir=tmp_path)
    assert daemon._core_ingest is None


def test_only_finished_data_is_sent_in_core_schema(store):
    append(store, [("session.created", {"title": "Chat", "cwd": "/work"})], turn=None)
    append(store, [
        ("turn.started", {"startedAt": AT, "source": "continuation"}),
        ("message.user", {"text": "Original user message", "attachments": [{"fileName": "notes.txt"}]}),
        ("message.assistant.delta", {"text": "Hello"}),
        ("message.assistant.delta", {"text": " world"}),
        ("thought.delta", {"text": "My "}),
        ("thought.delta", {"text": "thought"}),
        ("message.assistant.completed", {"text": "Hello world"}),
        ("tool.call.started", {"callId": "call-1", "name": "read", "input": {"path": "notes.txt"}}),
        ("tool.call.updated", {"callId": "call-1", "deltaOutput": "transient output"}),
        ("tool.call.completed", {"callId": "call-1", "output": "final output", "ok": True, "durationMs": 12}),
        ("tool.call.started", {"callId": "unfinished", "name": "read"}),
        ("turn.ended", {"status": "completed", "endedAt": AT + 123, "usage": {"in": 10, "out": 12}}),
        ("session.running", {"running": False}),
    ])
    append(store, [
        ("turn.started", {"startedAt": AT}),
        ("message.user", {"text": "open turn text"}),
        ("message.assistant.delta", {"text": "open turn delta"}),
    ], turn="in-progress")
    append(store, [
        ("message.user", {"text": "failed turn text"}),
        ("turn.ended", {"status": "failed", "endedAt": AT + 500}),
    ], turn="failed")
    requests = []

    def capture(request):
        assert request.method == "POST"
        assert str(request.url) == f"{CORE}/api/v1/fleet/ingest/batch"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["content-type"] == "application/json"
        assert set(request.extensions["timeout"].values()) == {30.0}
        payload = json.loads(request.content)
        requests.append(payload)
        return ack(payload)

    asyncio.run(uploader(store, capture).upload_session(SESSION))
    assert requests == [{
        "session": {
            "externalSessionId": SESSION, "provider": "hermes", "title": "Chat", "cwd": "/work",
            "headEpoch": EPOCH, "headNodeSeq": 13, "lastTurnAt": AT + 123,
        },
        "turns": [{
            "turnId": "turn-1", "status": "completed", "source": "continuation",
            "startedAt": AT, "endedAt": AT + 123, "usage": {"in": 10, "out": 12}, "nodeSeq": 13,
        }],
        "messages": [
            {"turnId": "turn-1", "messageKey": "turn-1:user:0", "role": "user", "text": "Original user message",
             "attachments": [{"fileName": "notes.txt"}], "nodeSeq": 3},
            {"turnId": "turn-1", "messageKey": "turn-1:assistant:0", "role": "assistant", "text": "Hello world",
             "thought": "My thought", "isPartial": False, "nodeSeq": 8},
        ],
        "toolCalls": [{
            "turnId": "turn-1", "callId": "call-1", "name": "read", "status": "completed",
            "input": {"path": "notes.txt"}, "outputPreview": "final output", "durationMs": 12, "nodeSeq": 11,
        }],
    }]
    assert waterline(store) == (EPOCH, 13)


def test_500_preserves_waterline_and_replay_keys(store):
    complete(store, count=2)
    requests = []

    def fail_then_ack(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(500) if len(requests) == 1 else httpx.Response(200, json={"ackedSeq": 42})

    async def run():
        ingest = uploader(store, fail_then_ack)
        await ingest.upload_session(SESSION)
        assert waterline(store) is None
        await uploader(store, fail_then_ack).upload_session(SESSION)
        await ingest.upload_session(SESSION)

    asyncio.run(run())
    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert [row["messageKey"] for row in requests[1]["messages"]] == ["turn-1:user:0", "turn-1:user:1"]
    assert waterline(store) == (EPOCH, 42)


@pytest.mark.parametrize("first_status", [200, 422])
def test_250_messages_split_and_resume_after_interruption(store, first_status):
    complete(store, count=250)
    requests = []

    def fail_second_batch(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1 and first_status == 422:
            return httpx.Response(422)
        return httpx.Response(500) if len(requests) == 2 else ack(payload)

    asyncio.run(uploader(store, fail_second_batch).upload_session(SESSION))
    assert [len(item["messages"]) for item in requests] == [200, 50]
    assert all(len(item[key]) <= 200 for item in requests for key in ("turns", "messages", "toolCalls"))
    assert requests[0]["session"]["headNodeSeq"] == 0
    assert waterline(store) == ((EPOCH, 0) if first_status == 200 else None)
    with EventStore(store.path) as reopened:
        asyncio.run(uploader(reopened, fail_second_batch).upload_session(SESSION))
    assert len(requests) == 3
    assert requests[1] == requests[2]
    assert [item["messageKey"] for item in requests[2]["messages"]] == [f"turn-1:user:{i}" for i in range(200, 250)]
    assert waterline(store) == (EPOCH, 252)


def test_422_discard_is_durable_and_waterline_is_unchanged(store, caplog):
    complete(store)
    calls = []

    def reject(request):
        calls.append(request)
        return httpx.Response(422, json={"detail": f"message 0 {TOKEN} /secret/project"})

    with caplog.at_level(logging.ERROR, logger="agent_node.core_ingest"):
        asyncio.run(uploader(store, reject).upload_session(SESSION))
        assert waterline(store) is None
        with EventStore(store.path) as reopened:
            asyncio.run(uploader(reopened, reject).upload_session(SESSION))
    assert len(calls) == 1
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert SESSION[:8] in caplog.text
    assert all(secret not in caplog.text for secret in (SESSION, "message 0", TOKEN, "/secret/project"))

    complete(store, turn="later")
    receipts = []

    def accept(request):
        receipts.append(json.loads(request.content))
        return ack(receipts[-1])

    asyncio.run(uploader(store, accept).upload_session(SESSION))
    assert [item["turnId"] for item in receipts[0]["turns"]] == ["later"]
    assert waterline(store) == (EPOCH, 6)


def test_delete_is_retried_after_restart_without_uploading_chat(store):
    complete(store)
    requests = []

    def delete(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(500) if len(requests) == 1 else ack(payload)

    async def run():
        ingest = uploader(store, delete)
        await ingest.queue_deletion(SESSION, "hermes")
        await ingest.upload_session(SESSION)
        with EventStore(store.path) as reopened:
            restarted = uploader(reopened, delete)
            await restarted.upload_session(SESSION)
            await restarted.upload_session(SESSION)

    asyncio.run(run())
    assert requests == [{
        "session": {"externalSessionId": SESSION, "provider": "hermes"},
        "deletedSessionIds": [SESSION],
    }] * 2


def test_background_loop_recovers_from_an_unexpected_exception(store):
    complete(store)
    calls = 0

    async def run():
        received = asyncio.Event()

        def flaky(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("a transport exception")
            received.set()
            return ack(json.loads(request.content))

        ingest = uploader(store, flaky)
        await ingest.start()
        try:
            await asyncio.wait_for(received.wait(), timeout=5)
        finally:
            await ingest.stop()

    asyncio.run(run())
    assert calls == 2


def test_backoff_caps_and_logs_only_from_the_third_failure(store, caplog):
    complete(store)
    available = False

    def capture(request):
        return ack(json.loads(request.content)) if available else httpx.Response(503)

    async def run():
        nonlocal available
        ingest = uploader(store, capture)
        loop = asyncio.get_running_loop()
        for count, expected in enumerate([1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300], 1):
            await ingest.upload_session(SESSION)
            failures, deadline = ingest._retries[SESSION]
            assert failures == count
            assert deadline - loop.time() == pytest.approx(expected, abs=0.1)
        available = True
        await ingest.upload_session(SESSION)
        assert SESSION not in ingest._retries

    with caplog.at_level(logging.WARNING, logger="agent_node.core_ingest"):
        asyncio.run(run())
    assert [record.args for record in caplog.records] == [(n, SESSION[:8]) for n in range(3, 12)]


def test_ongoing_turn_can_finish_after_an_interleaved_turn_was_acked(store):
    append(store, [("turn.started", {"startedAt": AT}), ("message.user", {"text": "first user"})])
    complete(store, turn="other")
    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        return ack(requests[-1])

    async def run():
        ingest = uploader(store, capture)
        await ingest.upload_session(SESSION)
        assert [row["turnId"] for row in requests[0]["turns"]] == ["other"]
        append(store, [
            ("message.assistant.completed", {"text": "final answer"}),
            ("turn.ended", {"status": "completed", "endedAt": AT + 500}),
        ])
        await ingest.upload_session(SESSION)

    asyncio.run(run())
    assert len(requests) == 2
    assert [row["text"] for row in requests[1]["messages"]] == ["first user", "final answer"]
    assert [row["nodeSeq"] for row in requests[1]["messages"]] == [2, 6]


def test_epoch_change_retains_acked_seq_and_reads_new_generation(store):
    complete(store, count=5)
    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        return ack(requests[-1])

    async def run():
        ingest = uploader(store, capture)
        await ingest.upload_session(SESSION)
        assert waterline(store) == (EPOCH, 7)
        store.set_epoch("epoch-2")
        complete(store, turn="new")
        await ingest.upload_session(SESSION)

    asyncio.run(run())
    assert [request["session"]["headEpoch"] for request in requests] == [EPOCH, "epoch-2"]
    assert requests[-1]["messages"][0]["nodeSeq"] == 2
    assert waterline(store) == ("epoch-2", 7)


def test_daemon_notifies_after_commit_and_runs_until_shutdown(tmp_path):
    async def run():
        config = NodeConfig(CORE, TOKEN, (tmp_path,), DirectTransferConfig(enabled=False), core_ingest_enabled=True)
        adapter = AsyncMock()
        daemon = AgentNodeDaemon(config, adapters={"hermes": adapter}, staging_dir=tmp_path)
        posted = asyncio.Event()
        release = asyncio.Event()
        deleted = asyncio.Event()
        payloads = []

        async def capture(request):
            payloads.append(json.loads(request.content))
            if "deletedSessionIds" in payloads[-1]:
                deleted.set()
            else:
                posted.set()
                await release.wait()
            return ack(payloads[-1])

        daemon._core_ingest._transport = httpx.MockTransport(capture)
        ws = AsyncMock()

        async def connection():
            prompt = PromptEvents("turn-1", "question", None)
            frame = {"provider": "hermes", "sessionId": SESSION, "runId": "turn-1"}
            await daemon._send_ws(ws, {**frame, "type": "Accepted"}, prompt=prompt)
            await daemon._send_ws(ws, {**frame, "type": "Completed", "text": "answer"}, prompt=prompt)
            await asyncio.wait_for(posted.wait(), timeout=3)
            await daemon.handle_command(ws, {"type": "session.delete", **frame})
            assert json.loads(ws.send.call_args.args[0])["type"] == "SessionDeleted"
            release.set()
            await asyncio.wait_for(deleted.wait(), timeout=3)
            await asyncio.Future()

        daemon.run_once = AsyncMock(side_effect=connection)
        task = asyncio.create_task(daemon.run_forever())
        try:
            await asyncio.wait_for(deleted.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        adapter.delete_session.assert_awaited_once_with(session_id=SESSION)
        assert [message["text"] for message in payloads[0]["messages"]] == ["question", "answer"]
        assert payloads[1]["deletedSessionIds"] == [SESSION]
        assert daemon._core_ingest._task is None

    asyncio.run(run())
