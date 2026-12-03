import asyncio
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.hermes_ws import _transcript_history
from agent_node.adapters.hermes_replay import merge_transcript_snapshot, normalize_gateway_replay
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon
from agent_node.session_events import DEFAULT_WINDOW_TURNS, EventStore, SessionEvent, SessionEventLog, fold, validate_event
from test_hermes_ws import wire_adapter  # noqa: F401  (pytest fixture)


def fixture_events(provider):
    path = Path(__file__).parent / "fixtures" / "session_events" / f"{provider}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(autouse=True)
def gateway_messages(monkeypatch):
    client = httpx.AsyncClient

    def mock(handler):
        def make(**options):
            return client(transport=httpx.MockTransport(handler), **options)

        monkeypatch.setattr("agent_node.adapters.hermes_ws.httpx.AsyncClient", make)

    mock(lambda _: httpx.Response(200, json={"messages": []}))
    return mock


@pytest.fixture
def make_node(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")
    monkeypatch.setattr("agent_node.session_events.Path.home", lambda: tmp_path)

    def make(**adapters):
        config = NodeConfig("http://127.0.0.1:48197", "local-test", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        return AgentNodeDaemon(config, adapters=adapters, staging_dir=tmp_path)

    return make


async def rpc(node, method, **params):
    ws = AsyncMock()
    await node.handle_command(ws, {"type": method, "_rpcId": "test-rpc", **params})
    ws.send.assert_awaited_once()
    frame = json.loads(ws.send.await_args.args[0])
    assert frame.keys() == {"type", "_rpcId", "result"}
    assert frame["type"] == "SessionReplayResult"
    assert frame["_rpcId"] == "test-rpc"
    return frame["result"]


def print_replay(provider, page, snapshot):
    messages = snapshot["snapshot"]["messages"]
    tools = sum(len(message["toolCalls"]) for message in messages)
    print(f"{provider} source={page['source']} events={len(page['events'])} "
          f"messages={len(messages)} tools={tools} lastSeq={snapshot['lastSeq']}")


def test_session_event_log_merges_compaction_detail_at_the_original_sequence(tmp_path):
    frame = {"type": "SessionCompacted", "sessionId": "session", "provider": "hermes", "messageId": "sys-cmp-42"}
    event = {"kind": "compacted", "at": 1000, "detail": {"summary": "Saved", "beforeTokens": 100}}
    with EventStore(tmp_path / "events.sqlite") as store:
        log = SessionEventLog(store)
        log.record({**frame, "systemEvent": event})
        log.record({**frame, "systemEvent": {**event, "at": 2000, "detail": {"beforeTokens": 120, "afterTokens": 25}}})
        [stored] = store.events_since("session", log.epoch, 0)
        assert stored["seq"] == store.max_seq("session", log.epoch) == 1
        assert stored["payload"] == {"messageId": "sys-cmp-42", "systemEvent": {
            **event, "detail": {"summary": "Saved", "beforeTokens": 120, "afterTokens": 25},
        }}


@pytest.mark.parametrize("provider", ["codex", "opencode"])
def test_node_snapshot_and_event_pages(make_node, provider):
    async def run():
        node = make_node()
        log = node._session_event_log
        original = fixture_events(provider)
        events = [{**event, "epoch": log.epoch} for event in original]
        session = events[0]["sessionId"]
        with log.store as store:
            for event in original + events:
                store.append(event)
            snapshot = await rpc(node, "session.snapshot", sessionId=session)
            assert snapshot == {"sessionId": session, "epoch": log.epoch, "source": "node",
                                "lastSeq": events[-1]["seq"], "snapshot": asdict(fold(events)),
                                "incomplete": False, "hasMoreBefore": False, "beforeCursor": None,
                                "pendingForms": [], "pendingApprovals": [], "todos": []}
            explicit = await rpc(node, "session.snapshot", sessionId=session, provider=provider,
                                 epoch=original[0]["epoch"])
            assert explicit == {**snapshot, "epoch": original[0]["epoch"],
                                "lastSeq": original[-1]["seq"], "snapshot": asdict(fold(original))}
            args = {"sessionId": session, "epoch": log.epoch}
            page = await rpc(node, "session.events.since", **args, lastSeq=0)
            assert page == {**args, "source": "node", "events": events, "hasMore": False}
            first = await rpc(node, "session.events.since", **args, lastSeq=0, limit=2)
            assert first == {**page, "events": events[:2], "hasMore": True}
            rest = await rpc(node, "session.events.since", **args, lastSeq=2)
            assert rest == {**page, "events": events[2:]}
            tail = await rpc(node, "session.events.since", **args, lastSeq=snapshot["lastSeq"])
            assert tail == {**page, "events": []}
            previous = await rpc(node, "session.events.since", sessionId=session,
                                 epoch=original[0]["epoch"], lastSeq=0)
            assert previous["events"] == original
            unknown = await rpc(node, "session.events.since", sessionId=session, epoch="unknown", lastSeq=10)
            assert unknown == {**tail, "snapshotRequired": True}
            print_replay(provider, page, snapshot)

    asyncio.run(run())


def test_node_snapshot_and_event_replay_after_restart(make_node):
    original = make_node()._session_event_log
    session, provider = "restarted-session", "codex"
    frame = {"sessionId": session, "provider": provider, "runId": "turn-1"}
    with original.store:
        original.store.set_epoch("epoch-a")
        original.record({**frame, "type": "Accepted"})
        original.record({**frame, "type": "TextDelta", "text": "Persisted "})
        original.record({**frame, "type": "TextDelta", "text": "reply"})
        original.record({**frame, "type": "Completed"})

    node = make_node()

    async def run():
        snapshot = await rpc(node, "session.snapshot", sessionId=session, provider=provider)
        assert snapshot["epoch"] == "epoch-a"
        assert snapshot["lastSeq"] == 6
        assert [message["text"] for message in snapshot["snapshot"]["messages"]] == ["Persisted reply"]
        assert snapshot["snapshot"]["turns"][0]["status"] == "completed"

        page = await rpc(node, "session.events.since", sessionId=session, epoch="epoch-a", lastSeq=2)
        assert page["epoch"] == "epoch-a"
        assert [(event["seq"], event["type"]) for event in page["events"]] == [
            (3, "message.assistant.delta"), (4, "message.assistant.delta"),
            (5, "turn.ended"), (6, "session.running"),
        ]
        assert page["hasMore"] is False
        unknown = await rpc(node, "session.events.since", sessionId=session, epoch="unknown", lastSeq=2)
        assert unknown == {"sessionId": session, "source": "node", "epoch": "epoch-b",
                           "events": [], "hasMore": False, "snapshotRequired": True}

    with node._session_event_log.store:
        node._session_event_log.store.set_epoch("epoch-b")
        asyncio.run(run())


def test_external_text_is_recorded_while_core_is_offline(make_node):
    node = make_node()
    node._ws = None
    log = node._session_event_log

    async def run():
        node._on_external_session_event("external", {"type": "message.delta", "payload": {"text": "offline"}})
        await asyncio.gather(*node._external_event_tasks)

        events = log.store.events_since("external", log.epoch, 0)
        assert [event["type"] for event in events] == [
            "turn.started", "session.running", "message.assistant.delta",
        ]
        assert len({event["turnId"] for event in events}) == 1
        assert events[-1]["payload"] == {"text": "offline"}

    with log.store:
        asyncio.run(run())


def test_external_process_activity_never_creates_a_turn_or_tool(make_node):
    node = make_node()
    node._ws = ws = AsyncMock()
    log = node._session_event_log
    sid = "external-process"

    async def run():
        for kind, payload in (
            ("agent.terminal.output", {"process_id": "proc_abc123", "chunk": "ready"}),
            ("status.update", {"kind": "process", "text": "Background process proc_abc123 completed (exit code 0)."}),
            ("status.update", {"kind": "process", "text": "Background Process Finished: sleep 8"}),
            ("turn.completed", {}),
        ):
            node._on_external_session_event(sid, {"type": kind, "payload": payload})
        await asyncio.gather(*node._external_event_tasks)

        frames = [json.loads(call.args[0]) for call in ws.send.await_args_list]
        assert [frame["type"] for frame in frames] == ["BackgroundProcessUpdate"] * 3
        assert frames[1]["processId"] == "proc_abc123"
        assert frames[1]["exitCode"] == 0
        assert "processId" not in frames[2]
        events = log.store.events_since(sid, log.epoch, 0)
        assert all(event["type"] == "process.updated" and event["turnId"] is None for event in events)
        snapshot = log.store.snapshot(sid, log.epoch)
        assert snapshot.messages == snapshot.turns == []
        assert snapshot.running is False

    with log.store:
        asyncio.run(run())


def test_typed_background_notification_links_only_its_process_across_restart(make_node):
    node = make_node()
    node._ws = ws = AsyncMock()
    log = node._session_event_log
    sid = "external-process"

    async def run():
        for turn, process in (("origin-a", "proc_abc123"), ("origin-b", "proc_def456")):
            await node._send_ws(ws, dict(type="Accepted", provider="hermes", sessionId=sid, runId=turn))
            await node._send_ws(ws, dict(type="ToolCallUpdate", provider="hermes", sessionId=sid, runId=turn,
                                         name="terminal", callId="terminal-" + turn, status="completed", processId=process))
            await node._send_ws(ws, dict(type="Completed", provider="hermes", sessionId=sid, runId=turn))
        log.store.close()  # no in-memory process owner map
        for process, origin in (("proc_def456", "origin-b"), ("proc_abc123", "origin-a"), ("proc_missing", None)):
            for typ, payload in (
                ("message.start", {"display_kind": "process_complete", "process_id": process}),
                ("thinking.delta", {"text": "think"}),
                ("message.delta", {"text": "done"}),
                ("message.complete", {"duration_s": 13.2}),
            ):
                node._on_external_session_event(sid, {"type": typ, "payload": payload})
            await asyncio.gather(*node._external_event_tasks)
            start, thought, reply, end = [json.loads(call.args[0]) for call in ws.send.await_args_list[-4:]]
            assert start["type"] == "ExternalRunStarted"
            assert start.get("episodeId") == origin
            assert {start["runId"], thought["runId"], reply["runId"], end["runId"]} == {start["runId"]}
            assert end["durationMs"] == 13200
            snapshot = log.store.snapshot(sid, log.epoch)
            assert snapshot.messages[-1].get("episodeId") == origin
            assert snapshot.messages[-1]["text"] == "done"
            assert snapshot.messages[-1]["durationMs"] == 13200

    with log.store:
        asyncio.run(run())


@pytest.mark.parametrize("start_event", [
    {"type": "message.start", "payload": {"turn_started_at": 1234.75}},
    {"type": "session.info", "payload": {"running": True, "turn_started_at": 1234.75}},
])
def test_external_start_records_turn_without_user_message(make_node, start_event):
    node = make_node()
    node._ws = None
    log = node._session_event_log

    async def run():
        node._on_external_session_event("external", start_event)
        await asyncio.gather(*node._external_event_tasks)

        events = log.store.events_since("external", log.epoch, 0)
        assert [event["type"] for event in events] == ["turn.started", "session.running"]
        assert events[0]["payload"]["source"] == "continuation"
        snapshot = log.store.snapshot("external", log.epoch)
        assert snapshot.messages == []
        assert len(snapshot.turns) == 1
        assert snapshot.turns[0]["turnId"] == snapshot.runId == "external-1234"
        assert snapshot.turns[0]["startedAt"] == 1234750
        assert snapshot.turns[0]["source"] == "continuation"
        assert snapshot.running is True

    with log.store:
        asyncio.run(run())


def test_duplicate_external_start_is_recorded_once(make_node):
    node = make_node()
    node._ws = None
    log = node._session_event_log

    async def run():
        for event in ({"type": "message.start"}, {"type": "message.start"},
                      {"type": "session.info", "payload": {"running": True}}):
            node._on_external_session_event("external", event)
        await asyncio.gather(*node._external_event_tasks)

        events = log.store.events_since("external", log.epoch, 0)
        assert [event["type"] for event in events] == ["turn.started", "session.running"]

    with log.store:
        asyncio.run(run())


def test_hermes_live_and_transcript_fold_the_same_background_episode(make_node):
    node = make_node()
    log = node._session_event_log
    node._ws = ws = AsyncMock()
    sid = "e2e"
    command_output = {"output": "Background process started", "session_id": "proc_eeff12"}
    notice = "[IMPORTANT: Background process proc_eeff12 completed normally (exit code 0).\nOutput:\nSTUDIOLO_BG_OK]"
    cases = [
        ("message.start", "start", {"text": "background command"}),
        ("tool.start", "start", {"tool_id": "call-a", "name": "terminal", "args": {"background": True}}),
        ("tool.complete", "start", {"tool_id": "call-a", "name": "terminal", "result": command_output}),
        ("message.delta", "start", {"text": "BG_STARTED"}),
        ("message.complete", "start", {}),
        ("agent.terminal.output", None, {"process_id": "proc_eeff12", "chunk": "STUDIOLO_BG_OK"}),
        ("session.info", None, {"running": True}),
        ("message.start", "finish", {"display_kind": "process_complete", "text": notice}),
        ("reasoning.delta", "finish", {"text": "thought"}),
        ("message.delta", "finish", {"text": "done"}),
        ("message.complete", "finish", {"duration_s": 13.2}),
    ]

    async def run():
        for kind, admission, payload in cases:
            node._on_external_session_event(sid, {
                "type": kind, "admission_id": admission, "payload": payload,
            })
        await asyncio.gather(*node._external_event_tasks)
        frames = [json.loads(call.args[0]) for call in ws.send.await_args_list]
        origin, resume = [frame for frame in frames if frame["type"] == "ExternalRunStarted"]
        link, = [frame for frame in frames if frame["type"] == "ExternalRunLinked"]
        assert link["episodeId"] == origin["runId"]
        assert link["runId"] == resume["runId"]
        snapshot = log.store.snapshot(sid, log.epoch)
        first, completion = snapshot.messages
        assert first["toolCalls"][0]["processExitCode"] == 0
        assert completion["episodeId"] == first["turnId"]
        assert completion["durationMs"] == 13200

    with log.store:
        asyncio.run(run())

    rows = [
        {"role": "user", "content": "background command", "turn_id": "start"},
        {"role": "assistant", "tool_calls": [{"id": "call-a", "name": "terminal"}], "turn_id": "start"},
        {"role": "tool", "content": json.dumps(command_output), "tool_call_id": "call-a", "turn_id": "start"},
        {"role": "assistant", "content": "BG_STARTED", "turn_id": "start"},
        {"role": "user", "display_kind": "process_complete", "content": notice, "turn_id": "finish"},
        {"role": "assistant", "content": "done", "turn_id": "finish"},
    ]
    _, events = normalize_gateway_replay(sid, "gateway", [
        {"seq": seq, "type": kind, "admission_id": admission, "at": seq * 1000, "payload": payload}
        for seq, (kind, admission, payload) in enumerate(cases, 1)
    ])
    snapshot = merge_transcript_snapshot(sid, rows, events)
    user, first, completion = snapshot.messages
    assert user["text"] == "background command"
    assert [tool["callId"] for tool in first["toolCalls"]] == ["call-a"]
    assert first["toolCalls"][0]["processExitCode"] == 0
    assert completion["text"] == "done"
    assert completion["episodeId"] == first["turnId"]
    assert completion["durationMs"] > 0

    # The shipped client defaults to legacy history, not the experimental epoch transport.
    standard_history = _transcript_history(rows)
    assert sum(message["role"] == "user" for message in standard_history) == 1
    assert sum(len(message.get("toolCalls", [])) for message in standard_history) == 1
    assistant_rows = [message for message in standard_history if message["role"] == "assistant"]
    assert len({message.get("episodeId") for message in assistant_rows}) == 1
    assert assistant_rows[0]["episodeId"]
    with log.store:
        node._enrich_background_history(sid, assistant_rows)
    assert assistant_rows[-1]["durationMs"] == 13200


def test_queued_external_events_are_recorded_when_core_disconnects(make_node, monkeypatch):
    node = make_node()
    log = node._session_event_log
    ws = AsyncMock()
    ws.__aenter__.return_value = ws
    ws.recv.return_value = json.dumps({"type": "NodeReady"})
    monkeypatch.setattr("agent_node.daemon.websockets.connect", lambda *args, **kwargs: ws)
    events_at_send = []

    async def incoming():
        yield "[]"
        node._on_external_session_event("external", {"type": "message.delta", "payload": {"text": "queued"}})

    async def send(raw):
        if json.loads(raw)["type"] == "TextDelta":
            events_at_send.extend(log.store.events_since("external", log.epoch, 0))
            raise OSError("Core disconnected")

    ws.__aiter__.side_effect = incoming
    ws.send.side_effect = send

    async def run():
        await node.run_once()
        assert node._ws is None
        await asyncio.gather(*node._external_event_tasks)

        assert [json.loads(call.args[0])["type"] for call in ws.send.await_args_list] == ["auth", "ExternalRunStarted", "TextDelta"]
        assert [event["type"] for event in events_at_send] == [
            "turn.started", "session.running", "message.assistant.delta",
        ]
        assert log.store.events_since("external", log.epoch, 0) == events_at_send

    with log.store:
        asyncio.run(run())


def test_session_older_uses_recorded_epoch_after_restart(make_node):
    original_node = make_node()
    original = original_node._session_event_log
    session, provider = "restarted-session", "codex"

    async def latest_page():
        for index in range(DEFAULT_WINDOW_TURNS + 5):
            frame = {"sessionId": session, "provider": provider, "runId": f"turn-{index}"}
            original.record({**frame, "type": "Accepted"})
            original.record({**frame, "type": "TextDelta", "text": str(index)})
            original.record({**frame, "type": "Completed"})
        return await rpc(original_node, "session.snapshot", sessionId=session)

    with original.store:
        original.store.set_epoch("epoch-a")
        latest = asyncio.run(latest_page())
    assert latest["epoch"] == "epoch-a"
    assert latest["hasMoreBefore"] is True

    node = make_node()

    async def run():
        older = await rpc(node, "session.older", sessionId=session, provider=provider,
                          beforeCursor=latest["beforeCursor"], limit=2)
        assert older["epoch"] == "epoch-a"
        assert [message["text"] for message in older["snapshot"]["messages"]] == ["3", "4"]
        assert older["hasMoreBefore"] is True

        first = await rpc(node, "session.older", sessionId=session, beforeCursor=older["beforeCursor"])
        assert first["epoch"] == "epoch-a"
        assert [message["text"] for message in first["snapshot"]["messages"]] == ["0", "1", "2"]
        assert first["hasMoreBefore"] is False
        assert first["beforeCursor"] is None

    with node._session_event_log.store:
        node._session_event_log.store.set_epoch("epoch-b")
        asyncio.run(run())


def test_gateway_ready_epoch_and_versioned_fixture(make_node, tmp_path, wire_adapter):
    events = [{**event, "epoch": "gateway-epoch"} for event in fixture_events("hermes")]
    session = events[0]["sessionId"]

    def dispatch(_, request):
        method, params = request["method"], request["params"]
        if method == "session.resume":
            return {"result": {"session_id": session, "info": {"cwd": str(tmp_path)}}}
        if method == "session.snapshot":
            return {"error": {"code": -32601, "message": "method not found"}}
        if method == "session.events.since":
            assert params["session_id"] == session
            assert params["replay_epoch"] == "gateway-epoch"
            return {"result": {"events": events[params["last_seen"]:], "latest_seq": events[-1]["seq"]}}
        assert method == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=False)
        node = make_node(hermes=adapter)
        try:
            with node._session_event_log.store as store:
                # This local copy stops early. The gateway remains authoritative.
                store.append({**events[0], "epoch": node._session_event_log.epoch})
                snapshot = await rpc(node, "session.snapshot", sessionId=session, provider="hermes")
                assert snapshot == {"sessionId": session, "epoch": "gateway-epoch", "source": "gateway",
                                    "lastSeq": events[-1]["seq"], "snapshot": asdict(fold(events)),
                                    "incomplete": False, "hasMoreBefore": False, "beforeCursor": None}
                args = {"sessionId": session, "epoch": snapshot["epoch"]}
                page = await rpc(node, "session.events.since", **args, lastSeq=0)
                assert page == {**args, "events": events, "hasMore": False, "source": "gateway"}
                assert await rpc(node, "session.events.since", **args, lastSeq=snapshot["lastSeq"]) == {
                    **page, "events": [],
                }
                print_replay("hermes-v1", page, snapshot)
        finally:
            await adapter.close()

    asyncio.run(run())


@pytest.fixture
def native_replay():
    path = Path(__file__).parent / "fixtures" / "session_events" / "hermes-native.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def transcript_rows():
    # Role order, finish reasons and tool references come from a real Hermes stored turn.
    path = Path(__file__).parent / "fixtures" / "session_events" / "hermes-transcript.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_transcript_fold_and_content_keys(transcript_rows):
    user, intermediate, first_tool, second_tool, assistant = transcript_rows
    second_tool = {**second_tool, "role": "assistant", "durationMs": 0}
    rows = [user, {**user, "id": 99}, intermediate, first_tool,
            {**first_tool, "content": "duplicate"}, second_tool, assistant]
    snapshot = merge_transcript_snapshot("session", rows, [])
    assert [(message["turnId"], message["role"], message["text"]) for message in snapshot.messages] == [
        ("t1", "user", "Verify two tools"), ("t1", "assistant", "Tools done."),
    ]
    tools = snapshot.messages[1]["toolCalls"]
    assert [(tool["callId"], tool["status"], tool["durationMs"]) for tool in tools] == [
        ("fixture-tool-1", "completed", None), ("fixture-tool-2", "completed", 0),
    ]
    assert tools[0]["output"] == first_tool["content"]
    assert json.loads(tools[0]["input"]) == {"command": "printf fixture"}
    assert len(snapshot.turns) == 1 and snapshot.turns[0]["status"] == "completed"
    assert snapshot.lastSeq == 0
    print(f"hermes-transcript turns={len(snapshot.turns)} users=1 tools={len(tools)} "
          f"durationMs={json.dumps([tool['durationMs'] for tool in tools])}")


def test_gateway_snapshot_merges_transcript_and_running_tail(
    make_node, tmp_path, wire_adapter, native_replay, transcript_rows, gateway_messages,
):
    public_id, stored_id = "hermes-public", "persisted/session"
    frames = native_replay["events"]
    runtime_id = frames[0]["session_id"]
    gateway_epoch = native_replay["replay_epoch"]
    for kind, payload in (("message.start", {"text": "Verify two tools"}), ("message.delta", {"text": "Still working"})):
        frames.append({"session_id": runtime_id, "replay_epoch": gateway_epoch, "seq": len(frames) + 1,
                       "admission_id": "live-turn", "type": kind, "payload": payload})
    rows = [
        {"role": "user", "content": "Earlier prompt", "timestamp": 1900000000},
        {"role": "assistant", "content": "Earlier answer", "timestamp": 1900000001},
        *transcript_rows,
        {"role": "user", "content": "Verify two tools"},
        {"role": "assistant", "finish_reason": "tool_calls", "tool_calls": [{"id": "open"}]},
    ]
    reads = []

    def messages(request):
        assert request.url.raw_path.startswith(b"/api/sessions/persisted%2Fsession/messages?")
        assert request.headers["X-Hermes-Session-Token"] == "fixture-dashboard"
        assert request.headers["Authorization"] == "Bearer fixture-dashboard"
        assert request.url.params["order"] == "oldest"
        assert request.url.params["include_compacted"] == "true"
        assert request.url.params["inline_images"] == "false"
        offset = int(request.url.params["offset"])
        reads.append(offset)
        return httpx.Response(200, json={"messages": rows[offset:offset + 2],
                                        "pagination": {"offset": offset, "limit": 2}})

    def dispatch(_, request):
        method, params = request["method"], request["params"]
        if method == "session.resume":
            return {"result": {"session_id": runtime_id, "stored_session_id": stored_id,
                               "replay_epoch": gateway_epoch, "info": {"cwd": str(tmp_path)}}}
        if method == "session.events.since":
            reads.append("events")
            assert params["session_id"] == runtime_id
            cursor = params["last_seen"]
            return {"result": {"events": frames[max(8, cursor):], "last_sequence": frames[-1]["seq"],
                               "truncated": cursor < 8}}
        assert method == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=False, replay_epoch=gateway_epoch)
        adapter._dashboard_token = "fixture-dashboard"
        node = make_node(hermes=adapter)
        try:
            response = await rpc(node, "session.snapshot", sessionId=public_id, provider="hermes")
            projected = response["snapshot"]
            assert reads == [0, 2, 4, 6, 8, "events"]
            assert response["incomplete"] is True
            assert [turn["turnId"] for turn in projected["turns"]] == ["t1", "t2", "live-turn"]
            assert [(message["turnId"], message["role"], message["text"]) for message in projected["messages"]] == [
                ("t1", "user", "Earlier prompt"), ("t1", "assistant", "Earlier answer"),
                ("t2", "user", "Verify two tools"), ("t2", "assistant", "Tools done."),
                ("live-turn", "user", "Verify two tools"), ("live-turn", "assistant", "Still working"),
            ]
            tools = projected["messages"][3]["toolCalls"]
            assert [tool["output"] for tool in tools] == [row["content"] for row in transcript_rows if row["role"] == "tool"]
            assert projected["running"] is True and projected["runId"] == "live-turn"
            delta = await rpc(node, "session.events.since", sessionId=public_id, epoch=response["epoch"], lastSeq=0)
            assert reads == [0, 2, 4, 6, 8, "events", "events"]
            assert "snapshot" not in delta and any(event["turnId"] == "fixture-turn" for event in delta["events"])
            assert response["lastSeq"] == projected["lastSeq"] == delta["events"][-1]["seq"]
            print(f"hermes-merged turns={len(projected['turns'])} messages={len(projected['messages'])} "
                  f"tools={len(tools)} running={projected['running']} lastSeq={response['lastSeq']}")
        finally:
            await adapter.close()

    gateway_messages(messages)
    asyncio.run(run())


def test_running_turn_overrides_transcript_with_explicit_id(transcript_rows):
    rows = [{**row, "turnId": "explicit"} for row in transcript_rows]
    frames = [
        {"type": "message.start", "seq": 1, "admission_id": "explicit", "payload": {"text": "Live prompt"}},
        {"type": "message.delta", "seq": 2, "admission_id": "explicit", "payload": {"text": "Live text"}},
    ]
    _, events = normalize_gateway_replay("session", "gateway", frames)
    snapshot = merge_transcript_snapshot("session", rows, events)
    assert snapshot == fold(events)
    assert snapshot.running


def test_epoch_transcript_keeps_compaction_rows_and_history_identity():
    rows = [
        {"role": "user", "content": "Prompt"},
        {"role": "assistant", "content": "Answer"},
        {"role": "system", "row_kind": "compaction", "row_id": 42, "timestamp": 120, "text": "Saved context"},
        {"role": "user", "content": "Next prompt"},
        {"role": "assistant", "content": "Next answer"},
        {"role": "system", "row_kind": "compaction", "row_id": 43, "timestamp": 130, "text": ""},
        {"role": "user", "content": "Unfinished prompt"},
    ]
    snapshot = merge_transcript_snapshot("session", rows, [])
    assert [row["role"] for row in snapshot.messages] == ["user", "assistant", "system", "user", "assistant", "system"]
    assert [(row["id"], row["systemEvents"][0]["detail"]) for row in snapshot.messages if row["role"] == "system"] == [
        ("sys-cmp-42", {"summary": "Saved context"}), ("sys-cmp-43", {}),
    ]


def test_canonical_epoch_snapshot_reads_compaction_across_ws_pages(make_node, tmp_path, wire_adapter, gateway_messages):
    sid = "stored"
    calls = []
    gateway_messages(lambda _: pytest.fail("canonical transcript must not use REST"))

    def dispatch(_, request):
        method, params = request["method"], request["params"]
        if method == "session.resume":
            return {"result": {"session_id": sid, "info": {"cwd": str(tmp_path)}}}
        if method == "session.transcript":
            calls.append(dict(params))
            if "cursor" not in params:
                return {"result": {"session_id": sid, "reset": True, "next_cursor": "older", "rows": [
                    {"row_kind": "compaction", "row_id": 42, "text": "Saved context", "timestamp": 120},
                    {"row_kind": "message", "role": "user", "text": "Next prompt"},
                    {"row_kind": "message", "role": "assistant", "text": "Next answer"},
                ]}}
            return {"result": {"session_id": sid, "reset": False, "next_cursor": None, "rows": [
                {"row_kind": "message", "role": "user", "text": "Prompt"},
                {"row_kind": "message", "role": "assistant", "text": "Answer"},
            ]}}
        if method == "session.events.since":
            return {"result": {"events": []}}
        assert method == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=True)
        node = make_node(hermes=adapter)
        try:
            result = await rpc(node, "session.snapshot", sessionId=sid, provider="hermes")
            assert result["incomplete"] is False
            messages = result["snapshot"]["messages"]
            assert [message["role"] for message in messages] == ["user", "assistant", "system", "user", "assistant"]
            assert messages[2]["id"] == "sys-cmp-42"
            assert messages[2]["systemEvents"] == [
                {"kind": "compacted", "at": 120_000, "detail": {"summary": "Saved context"}},
            ]
            params = {"session_id": sid, "order": "latest", "limit": 500}
            assert calls == [params, {**params, "cursor": "older"}]
        finally:
            await adapter.close()
            node._session_event_log.store.close()

    asyncio.run(run())


def test_epoch_snapshot_restores_logged_boundary_when_rest_omits_it(make_node, tmp_path, wire_adapter, gateway_messages):
    sid = "stored"
    rows = [
        {"id": 1, "role": "user", "content": "Prompt", "timestamp": 100},
        {"id": 42, "role": "user", "display_kind": "hidden", "timestamp": 120},
        {"id": 43, "role": "assistant", "content": "Answer", "timestamp": 130},
    ]
    gateway_messages(lambda _: httpx.Response(200, json={"messages": rows}))

    def dispatch(_, request):
        if request["method"] == "session.resume":
            return {"result": {"session_id": sid, "stored_session_id": sid, "info": {"cwd": str(tmp_path)}}}
        if request["method"] == "session.events.since":
            return {"result": {"events": []}}
        assert request["method"] == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=False)
        node = make_node(hermes=adapter)
        log = node._session_event_log
        event = {"kind": "compacted", "at": 120_000, "detail": {"summary": "Saved", "beforeTokens": 142_000}}
        scope = {"provider": "hermes", "sessionId": sid, "runId": "run"}
        try:
            log.record({"type": "SessionCompacting", **scope})
            log.record({"type": "SessionCompacted", **scope, "messageId": "sys-cmp-42", "systemEvent": event})
            assert [row["type"] for row in log.store.events_since(sid, log.epoch, 0)] == ["context.compacted"]
            snapshot = await rpc(node, "session.snapshot", sessionId=sid, provider="hermes")
            messages = snapshot["snapshot"]["messages"]
            assert [row["role"] for row in messages] == ["user", "system", "assistant"]
            assert messages[1]["id"] == "sys-cmp-42" and messages[1]["systemEvents"] == [event]
            rows[1] = {"row_kind": "compaction", "row_id": 42, "text": "Saved", "timestamp": 120}
            snapshot = await rpc(node, "session.snapshot", sessionId=sid, provider="hermes")
            assert snapshot["snapshot"]["messages"] == messages
        finally:
            await adapter.close()
            log.store.close()

    asyncio.run(run())


def test_unmatched_event_turns_preserve_same_text_and_live_suffix():
    rows = [{"role": "user", "content": "Older prompt"}, {"role": "assistant", "content": "Same answer"}]
    # The newer turn completed after the transcript was read. The retained window
    # also has a delta whose start and running event are missing.
    frames = [
        {"type": "message.start", "seq": 1, "admission_id": "new", "payload": {"text": "Newer prompt"}},
        {"type": "message.complete", "seq": 2, "admission_id": "new", "payload": {"text": "Same answer"}},
        {"type": "message.delta", "seq": 4, "admission_id": "live", "payload": {"text": "Live reply"}},
    ]
    _, events = normalize_gateway_replay("session", "gateway", frames)
    snapshot = merge_transcript_snapshot("session", rows, events)
    assert [turn["turnId"] for turn in snapshot.turns] == ["t1", "new", "live"]
    assert [message["text"] for message in snapshot.messages] == [
        "Older prompt", "Same answer", "Newer prompt", "Same answer", "Live reply",
    ]
    assert snapshot.running and snapshot.runId == "live"


def test_gateway_without_messages_returns_event_snapshot(
    make_node, tmp_path, wire_adapter, native_replay, gateway_messages,
):
    frames = native_replay["events"]
    session = frames[0]["session_id"]
    gateway_epoch = native_replay["replay_epoch"]

    def dispatch(_, request):
        if request["method"] == "session.resume":
            return {"result": {"session_id": session, "replay_epoch": gateway_epoch, "info": {"cwd": str(tmp_path)}}}
        if request["method"] == "session.transcript":
            return {"error": {"code": 4001, "message": "not_found"}}
        if request["method"] == "session.events.since":
            return {"result": native_replay}
        assert request["method"] == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=True)
        node = make_node(hermes=adapter)
        try:
            response = await rpc(node, "session.snapshot", sessionId=session)
            _, events = normalize_gateway_replay(session, gateway_epoch, frames)
            assert response["incomplete"] is True
            assert response["snapshot"] == asdict(fold(events))
            assert [message["text"] for message in response["snapshot"]["messages"]] == [
                "Verify two tools", "Tools done.",
            ]
            print(f"hermes-transcript-not-found incomplete={response['incomplete']} "
                  f"messages={len(response['snapshot']['messages'])} lastSeq={response['lastSeq']}")
        finally:
            await adapter.close()

    gateway_messages(lambda _: pytest.fail("canonical transcript must not use REST"))
    asyncio.run(run())


def test_gateway_native_epoch_pagination_and_projection(make_node, tmp_path, wire_adapter, native_replay):
    frames = native_replay["events"]
    gateway_epoch = native_replay["replay_epoch"]
    runtime_id = frames[0]["session_id"]
    session = "public-hermes-session"

    def dispatch(_, request):
        method, params = request["method"], request["params"]
        if method == "session.resume":
            assert params["session_id"] == session
            return {"result": {"session_id": runtime_id, "replay_epoch": gateway_epoch,
                               "info": {"cwd": str(tmp_path)}}}
        if method == "session.transcript":
            return {"result": {"rows": []}}
        if method == "session.events.since":
            assert params["session_id"] == runtime_id
            assert params["replay_epoch"] == gateway_epoch
            cursor = params["last_seen"]
            page = frames[cursor:cursor + 5]
            return {"result": {**native_replay, "events": page, "count": len(page),
                               "last_sequence": frames[-1]["seq"], "latest_seq": frames[-1]["seq"],
                               "has_more": cursor + len(page) < len(frames)}}
        assert method == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=True)
        node = make_node(hermes=adapter)
        try:
            snapshot = await rpc(node, "session.snapshot", sessionId=session)
            epoch = snapshot["epoch"]
            assert epoch == f"hermes-v1:{gateway_epoch}"
            assert snapshot.keys() == {"sessionId", "epoch", "source", "lastSeq", "snapshot",
                                       "incomplete", "hasMoreBefore", "beforeCursor"}
            assert snapshot["source"] == "gateway" and snapshot["sessionId"] == session
            assert snapshot["incomplete"] is False
            projected = snapshot["snapshot"]
            assert projected["running"] is False and projected["runId"] is None
            assert len(projected["turns"]) == sum(frame["type"] == "message.start" for frame in frames) == 1
            assert projected["turns"][0] == {
                "turnId": "fixture-turn", "participantId": "hermes", "startedAt": None,
                "endedAt": None, "status": "completed", "usage": {}, "source": "prompt",
            }
            user, assistant = projected["messages"]
            assert (user["role"], user["text"]) == ("user", "Verify two tools")
            assert (assistant["role"], assistant["text"], assistant["thought"]) == (
                "assistant", "Tools done.", "Check the tool results.",
            )
            assert [tool["callId"] for tool in assistant["toolCalls"]] == ["fixture-tool-1", "fixture-tool-2"]
            assert all(tool["status"] == "completed" for tool in assistant["toolCalls"])

            args = {"sessionId": session, "epoch": epoch}
            events = []
            cursor = 0
            while True:
                page = await rpc(node, "session.events.since", **args, lastSeq=cursor, limit=2)
                assert page.keys() == {"sessionId", "epoch", "source", "events", "hasMore"}
                assert (page["source"], page["sessionId"], page["epoch"]) == ("gateway", session, epoch)
                assert 0 < len(page["events"]) <= 2
                for event in page["events"]:
                    validate_event(event)
                    cursor += 1
                    assert event.keys() == SessionEvent.__required_keys__
                    assert (event["sessionId"], event["epoch"], event["seq"]) == (session, epoch, cursor)
                    assert (event["participantId"], event["at"]) == ("hermes", 0)
                    assert event["turnId"] == (None if event["type"].startswith("session.") else "fixture-turn")
                events.extend(page["events"])
                if not page["hasMore"]:
                    break
            assert [(event["type"], event["payload"]) for event in events] == [
                ("turn.started", {"startedAt": 0}),
                ("message.user", {"text": "Verify two tools"}),
                ("session.running", {"running": True, "runId": "fixture-turn"}),
                ("thought.delta", {"text": "Check the tool results."}),
                ("tool.call.started", {"callId": "fixture-tool-1", "name": "terminal",
                                       "input": {"command": "printf fixture-1"}}),
                ("tool.call.updated", {"callId": "fixture-tool-1", "name": "terminal", "status": "running",
                                       "progress": 0.5, "deltaOutput": "Running"}),
                ("tool.call.completed", {"callId": "fixture-tool-1", "name": "terminal", "ok": True,
                                         "input": {"command": "printf fixture-1"},
                                         "output": '{"output": "fixture-1", "exit_code": 0}'}),
                ("tool.call.started", {"callId": "fixture-tool-2", "name": "terminal",
                                       "input": {"command": "printf fixture-2"}}),
                ("tool.call.completed", {"callId": "fixture-tool-2", "name": "terminal", "ok": True,
                                         "input": {"command": "printf fixture-2"},
                                         "output": '{"output": "fixture-2", "exit_code": 0}'}),
                ("message.assistant.delta", {"text": "Tools "}),
                ("message.assistant.delta", {"text": "done."}),
                ("message.assistant.completed", {"text": "Tools done."}),
                ("turn.ended", {"endedAt": 0, "status": "completed"}),
                ("session.running", {"running": False}),
            ]
            assert snapshot["lastSeq"] == projected["lastSeq"] == cursor == 14
            assert asdict(fold(events)) == projected
            tail = await rpc(node, "session.events.since", **args, lastSeq=cursor)
            assert tail == {**page, "events": []}
            stale = await rpc(node, "session.events.since", sessionId=session, epoch=gateway_epoch, lastSeq=cursor)
            assert stale == {**tail, "snapshotRequired": True}
            print_replay("hermes-native", {**page, "events": events}, snapshot)

            for kind, payload in (("message.start", {"text": "Next prompt"}), ("message.delta", {"text": "Next"})):
                frames.append({"session_id": runtime_id, "replay_epoch": gateway_epoch, "seq": len(frames) + 1,
                               "admission_id": "fixture-turn-2", "type": kind, "payload": payload})
            new_page = await rpc(node, "session.events.since", **args, lastSeq=cursor)
            assert new_page["epoch"] == epoch and new_page["hasMore"] is False
            assert [(event["seq"], event["type"]) for event in new_page["events"]] == [
                (15, "turn.started"), (16, "message.user"), (17, "session.running"), (18, "message.assistant.delta"),
            ]
            new_snapshot = await rpc(node, "session.snapshot", sessionId=session)
            assert new_snapshot["epoch"] == epoch
            assert new_snapshot["snapshot"] == asdict(fold(events + new_page["events"]))
            assert new_snapshot["snapshot"]["runId"] == "fixture-turn-2"
        finally:
            await adapter.close()

    asyncio.run(run())


@pytest.mark.parametrize("withhold_retained_frames", [False, True], ids=["legacy", "authority"])
def test_gateway_truncated_replay(make_node, tmp_path, wire_adapter, native_replay, withhold_retained_frames):
    frames = native_replay["events"]
    session = frames[0]["session_id"]
    gateway_epoch = native_replay["replay_epoch"]
    evicted_through = 0

    def dispatch(_, request):
        method, params = request["method"], request["params"]
        if method == "session.resume":
            return {"result": {"session_id": session, "replay_epoch": gateway_epoch, "info": {"cwd": str(tmp_path)}}}
        if withhold_retained_frames and method == "session.transcript":
            return {"result": {"rows": []}}
        if method == "session.events.since":
            cursor = params["last_seen"]
            truncated = cursor < evicted_through
            available = frames[max(cursor, evicted_through):]
            if truncated and withhold_retained_frames:
                available = []
            return {"result": {**native_replay, "events": available, "count": len(available), "truncated": truncated,
                               "snapshot_required": truncated and withhold_retained_frames}}
        assert method == "client.capabilities"
        return {"result": {}}

    async def run():
        nonlocal evicted_through
        adapter, _ = wire_adapter(dispatch, canonical=withhold_retained_frames, replay_epoch=gateway_epoch)
        node = make_node(hermes=adapter)
        try:
            full = await rpc(node, "session.snapshot", sessionId=session)
            evicted_through = 8
            partial = await rpc(node, "session.snapshot", sessionId=session)
            assert partial["source"] == "gateway"
            assert partial["epoch"] != full["epoch"]
            assert partial["incomplete"] is True
            assert partial["lastSeq"] == partial["snapshot"]["lastSeq"] == 6
            assistant, = partial["snapshot"]["messages"]
            assert assistant["text"] == "Tools done."
            assert [tool["callId"] for tool in assistant["toolCalls"]] == ["fixture-tool-2"]

            args = {"sessionId": session, "epoch": partial["epoch"]}
            first = await rpc(node, "session.events.since", **args, lastSeq=0)
            assert first["snapshotRequired"] is True
            assert asdict(fold(first["events"])) == partial["snapshot"]
            tail = await rpc(node, "session.events.since", **args, lastSeq=partial["lastSeq"])
            assert tail == {**args, "source": "gateway", "events": [], "hasMore": False}
            stale = await rpc(node, "session.events.since", sessionId=session,
                              epoch=full["epoch"], lastSeq=full["lastSeq"])
            assert stale == {**tail, "snapshotRequired": True}
            print(f"hermes-truncated source={partial['source']} incomplete={partial['incomplete']} "
                  f"messages={len(partial['snapshot']['messages'])} lastSeq={partial['lastSeq']}")

            evicted_through = len(frames)
            empty = await rpc(node, "session.snapshot", sessionId=session)
            assert empty["incomplete"] is True
            assert empty["lastSeq"] == empty["snapshot"]["lastSeq"] == 0
            assert empty["snapshot"]["messages"] == []
        finally:
            await adapter.close()

    asyncio.run(run())


def test_native_payload_uses_contract_fields_and_preserves_known_times():
    updates = [
        ("session.info", {"cwd": "/fixture", "pending": [], "stored_session_id": "internal"}),
        ("message.start", {"turn_id": "explicit-turn", "started_at": 1000}),
        ("message.user", {"text": "attachment", "session_id": "internal", "attachments": [
            {"artifact_id": "artifact", "file_name": "report.txt", "size_bytes": 42, "local_path": "/private"},
        ]}),
        ("approval.request", {"prompt_id": "approve", "command": "example", "execution_generation": 1}),
        ("approval.settled", {"prompt_id": "approve", "choice": "once"}),
        ("tool.complete", {"tool_call_id": "tool", "tool_name": "terminal", "is_error": True, "duration_s": 0.25}),
        ("notice", {"message": "gateway notice", "replay_epoch": "internal"}),
        ("message.complete", {"text": "final", "reasoning": "thought", "status": "interrupted",
                             "ended_at": 1600, "turn_usage": {"input": 20, "output": 10}, "usage": {"input": 100}}),
        ("todo.updated", {"todos": []}),
    ]
    frames = [{"type": kind, "payload": payload, "seq": seq, "at": 1000 + seq}
              for seq, (kind, payload) in enumerate(updates, 1)]
    frames.append({"type": "legacy.control", "seq": len(frames) + 1})
    _, events = normalize_gateway_replay("session", "epoch", frames)
    payloads = {event["type"]: event["payload"] for event in events}
    assert payloads["session.created"] == {"cwd": "/fixture", "provider": "hermes"}
    assert payloads["message.user"] == {"text": "attachment", "attachments": [
        {"artifactId": "artifact", "fileName": "report.txt", "sizeBytes": 42},
    ]}
    assert payloads["approval.requested"] == {"requestId": "approve", "command": "example"}
    assert payloads["approval.resolved"] == {"requestId": "approve", "decision": "allow_once"}
    assert payloads["tool.call.completed"] == {"callId": "tool", "name": "terminal", "ok": False, "durationMs": 250}
    assert payloads["notice"] == {"text": "gateway notice", "level": "info", "source": "hermes"}
    assert "todo.updated" not in payloads
    snapshot = fold(events)
    turn, = snapshot.turns
    assert (turn["turnId"], turn["durationMs"], turn["status"]) == ("explicit-turn", 600, "cancelled")
    assert snapshot.usage == {"in": 20, "out": 10}


def test_gateway_without_ready_epoch_uses_node_side_log(make_node, wire_adapter):
    def dispatch(_, request):
        assert request["method"] == "client.capabilities"
        return {"result": {}}

    async def run():
        adapter, _ = wire_adapter(dispatch, canonical=True, replay_epoch=None)
        node = make_node(hermes=adapter)
        log = node._session_event_log
        original = fixture_events("hermes")
        events = [{**event, "epoch": log.epoch} for event in original]
        session = events[0]["sessionId"]
        try:
            with log.store as store:
                for event in original + events:
                    store.append(event)
                snapshot = await rpc(node, "session.snapshot", sessionId=session)
                assert snapshot == {"sessionId": session, "source": "node", "epoch": log.epoch,
                                    "lastSeq": events[-1]["seq"], "snapshot": asdict(fold(events)),
                                    "incomplete": True, "hasMoreBefore": False, "beforeCursor": None,
                                    "pendingForms": [], "pendingApprovals": [], "todos": []}
                old = await rpc(node, "session.events.since", sessionId=session, epoch="old-gateway", lastSeq=100)
                assert old == {"sessionId": session, "source": "node", "epoch": log.epoch,
                               "events": [], "hasMore": False, "snapshotRequired": True}
                since = await rpc(node, "session.events.since", sessionId=session, epoch=log.epoch, lastSeq=0)
                assert since == {"sessionId": session, "source": "node", "epoch": log.epoch,
                                 "events": events, "hasMore": False}
                prior_epoch = original[0]["epoch"]
                prior = await rpc(node, "session.events.since", sessionId=session, epoch=prior_epoch, lastSeq=0)
                assert prior == {**since, "epoch": prior_epoch, "events": original}
                print_replay("hermes-fallback", since, snapshot)
        finally:
            await adapter.close()

    asyncio.run(run())


def test_session_replay_disabled(make_node, monkeypatch, wire_adapter):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "0")

    async def run():
        adapter, sockets = wire_adapter(lambda *_: pytest.fail("gateway contacted with replay off"), canonical=True)
        node = make_node(hermes=adapter)
        assert await rpc(node, "session.snapshot", sessionId="s", provider="hermes") == {
            "code": "unsupported", "source": "node",
        }
        assert await rpc(node, "session.events.since", sessionId="s", epoch="ep", lastSeq=0) == {
            "code": "unsupported", "source": "node",
        }
        assert not sockets

    asyncio.run(run())
