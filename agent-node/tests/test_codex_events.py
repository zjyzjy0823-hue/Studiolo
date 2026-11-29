"""Codex notification mapping without launching an app server."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_node.adapters import codex
from agent_node.adapters.codex import ActiveTurn, CodexAdapter


EVENT_IDS = {"sessionId": "thread-1", "runId": "turn-1", "requestId": "request-1"}
SUMMARY_DELTA = "item/reasoning/summaryTextDelta"
TEXT_DELTA = "item/reasoning/textDelta"
MCP_PROGRESS = "item/mcpToolCall/progress"
PATCH_UPDATED = "item/fileChange/patchUpdated"
PLAN_DELTA = "item/plan/delta"
PLAN_UPDATED = "turn/plan/updated"


def _active_turn(events, run_id=EVENT_IDS["runId"], request_id=EVENT_IDS["requestId"]):
    async def emit(event):
        events.append(event)

    async def approve(*_args):
        pytest.fail("An event notification should not request approval")

    return ActiveTurn(
        request_id=request_id,
        model="demo",
        emit=emit,
        approve=approve,
        done=asyncio.get_running_loop().create_future(),
        run_id=run_id,
        ready=True,
    )


async def _dispatch(tmp_path, *notifications):
    adapter = CodexAdapter((tmp_path,))
    events = []
    active = _active_turn(events)
    for method, params in notifications:
        await adapter._dispatch_notification(
            EVENT_IDS["sessionId"], active, method, {"turnId": active.run_id, **params},
        )
    return events


@pytest.mark.parametrize("item_type", ["contextcompaction", "ContextCompaction", "contextCompaction"])
def test_compaction_matches_case_in_rollout_and_bypasses_mismatched_turn_id(tmp_path, item_type):
    item = {"type": item_type, "id": "compaction-item"}
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("\n".join(map(json.dumps, [
        {"type": "session_meta", "payload": {"id": EVENT_IDS["sessionId"]}},
        {"type": "event_msg", "payload": {"type": "item_completed", "item": item}},
    ])))
    history = codex._read_rollout_messages(rollout, EVENT_IDS["sessionId"], 8)
    notification = ("item/completed", {"item": item, "turnId": "upstream-compaction-turn"})
    [frame] = asyncio.run(_dispatch(tmp_path, notification, notification))
    assert frame["type"] == "SessionCompacted"
    assert frame["messageId"] == history[0]["id"] == "sys-cmp-compaction-item"
    assert {key: frame[key] for key in EVENT_IDS} == EVENT_IDS


def test_manual_compaction_shares_dedup_with_live_and_external_routes(tmp_path):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        sid = EVENT_IDS["sessionId"]
        external = adapter.on_external_compaction = AsyncMock()
        params = {"threadId": sid, "turnId": "manual", "item": {"id": "manual-item", "type": "ContextCompaction"}}
        proc = AsyncMock()

        async def rpc(method, _params):
            if method == "thread/compact/start":
                await adapter._on_notification("item/completed", params)
                await adapter._on_notification("item/completed", params)
            return {}

        proc.call.side_effect = rpc
        adapter._ensure_proc = AsyncMock(return_value=proc)
        adapter._resume_thread = AsyncMock()
        completed = await adapter.compact_session(session_id=sid)
        assert completed["messageId"] == "sys-cmp-manual-item"
        events = []
        adapter._turns[sid] = _active_turn(events)
        await adapter._on_notification("item/completed", params)
        adapter._turns.pop(sid)
        await adapter._on_notification("item/completed", params)
        assert events == []
        external.assert_not_awaited()

        unknown = {**params, "turnId": "external-turn", "item": {**params["item"], "id": "external-item"}}
        adapter.on_external_compaction = None
        await adapter._on_notification("item/completed", unknown)
        adapter.on_external_compaction = external
        await adapter._on_notification("item/completed", unknown)
        await adapter._on_notification("item/completed", unknown)
        [call] = external.await_args_list
        assert call.args[0]["runId"] == "external-turn"
        assert call.args[0]["messageId"] == "sys-cmp-external-item"

    asyncio.run(run())


@pytest.mark.parametrize("first,second", [(SUMMARY_DELTA, TEXT_DELTA), (TEXT_DELTA, SUMMARY_DELTA)])
def test_reasoning_uses_only_the_first_stream_for_each_item(tmp_path, first, second):
    events = asyncio.run(_dispatch(
        tmp_path,
        (first, {"itemId": "reasoning-1", "delta": "first stream"}),
        (second, {"itemId": "reasoning-1", "delta": "other stream"}),
        (first, {"itemId": "reasoning-1", "delta": " continued"}),
        (second, {"itemId": "reasoning-1", "delta": "other stream continued"}),
        (TEXT_DELTA, {"itemId": "reasoning-2", "delta": "separate item"}),
    ))

    assert events == [
        {"type": "ThoughtDelta", "text": "first stream", **EVENT_IDS},
        {"type": "ThoughtDelta", "text": " continued", **EVENT_IDS},
        {"type": "ThoughtDelta", "text": "separate item", **EVENT_IDS},
    ]


def test_reasoning_keeps_summary_chunks_and_accepts_missing_item_ids(tmp_path):
    events = asyncio.run(_dispatch(
        tmp_path,
        (SUMMARY_DELTA, {"delta": "summary"}),
        (SUMMARY_DELTA, {"delta": " continued"}),
        (TEXT_DELTA, {"delta": "duplicate without an ID"}),
        (TEXT_DELTA, {"contentIndex": 0, "delta": "indexed text"}),
        (TEXT_DELTA, {"contentIndex": 0, "delta": " continued indexed text"}),
        (TEXT_DELTA, {"contentIndex": 1, "delta": "another index"}),
    ))

    assert events == [
        {"type": "ThoughtDelta", "text": text, **EVENT_IDS}
        for text in ("summary", " continued", "indexed text", " continued indexed text", "another index")
    ]


def test_reasoning_text_delta_without_summary(tmp_path):
    events = asyncio.run(_dispatch(tmp_path, (TEXT_DELTA, {"delta": "text alone"})))

    assert events == [{"type": "ThoughtDelta", "text": "text alone", **EVENT_IDS}]


def test_reasoning_text_stream_emits_all_chunks_in_order(tmp_path):
    chunks = ("First", " and second", " and third")
    events = asyncio.run(_dispatch(
        tmp_path,
        *((TEXT_DELTA, {"itemId": "reasoning-1", "delta": chunk}) for chunk in chunks),
    ))

    assert events == [{"type": "ThoughtDelta", "text": chunk, **EVENT_IDS} for chunk in chunks]


def test_mcp_progress_uses_tool_metadata_and_running_status(tmp_path):
    events = asyncio.run(_dispatch(
        tmp_path,
        ("item/started", {"item": {"id": "call-1", "type": "mcpToolCall", "tool": "search"}}),
        (MCP_PROGRESS, {"itemId": "call-1", "message": "Searching…"}),
        (MCP_PROGRESS, {"itemId": "call-2", "message": "Waiting…"}),
        (MCP_PROGRESS, {"itemId": "call-1"}),
        (MCP_PROGRESS, {"itemId": "call-1", "message": ""}),
    ))

    assert events[0]["callId"] == "call-1"
    assert events[1:] == [
        {
            "type": "ToolCallUpdate", "callId": "call-1", "status": "running",
            "name": "search", "title": "search", "deltaOutput": "Searching…", **EVENT_IDS,
        },
        {
            "type": "ToolCallUpdate", "callId": "call-2", "status": "running",
            "name": "mcpToolCall", "title": "mcpToolCall", "deltaOutput": "Waiting…", **EVENT_IDS,
        },
    ]


@pytest.mark.parametrize("typed_kind", [False, True], ids=["string-kind", "object-kind"])
def test_patch_updated_emits_diff_snapshot(tmp_path, typed_kind):
    patches = [
        ("new.py", "add", "+++ b/new.py\n+first\n+second\n", "A", 2, 0),
        ("old.py", "delete", "--- a/old.py\r\n-first\r\n-second\r\n", "D", 0, 2),
        ("app.py", "update", "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+new", "M", 1, 1),
        ("other.py", "unknown", "+other\n", "M", 1, 0),
    ]
    changes = [
        {"path": path, "kind": {"type": kind} if typed_kind else kind, "diff": patch}
        for path, kind, patch, *_ in patches
    ]
    events = asyncio.run(_dispatch(tmp_path, (PATCH_UPDATED, {"changes": changes})))

    assert events == [{
        "type": "DiffSnapshot",
        "perTurn": True,
        "files": [
            {"path": path, "status": status, "additions": added, "deletions": removed, "patch": patch}
            for path, _, patch, status, added, removed in patches
        ],
        "additions": 4,
        "deletions": 3,
        **EVENT_IDS,
    }]


def test_patch_updated_ignores_empty_changes(tmp_path):
    events = asyncio.run(_dispatch(tmp_path, (PATCH_UPDATED, {"changes": []}), (PATCH_UPDATED, {})))

    assert events == []


def test_plan_delta_logs_and_full_plan_still_emits_todo(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG, logger=CodexAdapter.__module__):
        events = asyncio.run(_dispatch(
            tmp_path,
            (PLAN_DELTA, {"itemId": "plan-1", "delta": "Inspect"}),
            (PLAN_UPDATED, {"plan": [{"step": "Inspect code", "status": "inProgress"}]}),
        ))

    assert (CodexAdapter.__module__, logging.DEBUG, "Codex plan delta itemId='plan-1' length=7") in caplog.record_tuples
    assert events == [{
        "type": "TodoUpdated",
        "items": [{"id": "0", "content": "Inspect code", "status": "in_progress"}],
        **EVENT_IDS,
    }]


def test_notifications_from_a_different_turn_are_ignored(tmp_path, caplog):
    notifications = [
        (SUMMARY_DELTA, {"delta": "stale summary"}),
        (TEXT_DELTA, {"delta": "stale text"}),
        (MCP_PROGRESS, {"message": "stale progress"}),
        (PATCH_UPDATED, {"changes": [{"path": "app.py", "kind": "add", "diff": "+stale"}]}),
        (PLAN_DELTA, {"delta": "stale plan delta"}),
        (PLAN_UPDATED, {"plan": [{"step": "Stale plan", "status": "completed"}]}),
    ]
    with caplog.at_level(logging.DEBUG, logger=CodexAdapter.__module__):
        events = asyncio.run(_dispatch(
            tmp_path,
            *((method, {**params, "turnId": "old-turn", "itemId": "item-1"}) for method, params in notifications),
            (TEXT_DELTA, {"itemId": "item-1", "delta": "current text"}),
        ))

    assert events == [{"type": "ThoughtDelta", "text": "current text", **EVENT_IDS}]
    assert all(record.name != CodexAdapter.__module__ for record in caplog.records)


async def _notify(adapter, method, *, thread_id=EVENT_IDS["sessionId"], **params):
    await adapter._on_notification(method, {"threadId": thread_id, **params})


@pytest.mark.parametrize("status,terminal_type", [("completed", "Completed"), ("failed", "Failed")])
def test_late_notifications_update_the_original_run(tmp_path, status, terminal_type):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        old_events, new_events = [], []
        thread_id, old_run_id = EVENT_IDS["sessionId"], EVENT_IDS["runId"]
        old = adapter._turns[thread_id] = _active_turn(old_events)
        item = {"id": "cmd-1", "type": "commandExecution"}
        await _notify(adapter, "item/started", turnId=old_run_id, item={**item, "command": "pwd"})
        terminal = {"id": old_run_id, "status": status}
        await _notify(adapter, "turn/completed", turn=terminal)
        assert old.done.done()
        del adapter._turns[thread_id]

        await _notify(adapter, "item/commandExecution/outputDelta", turnId=old_run_id, itemId="cmd-1", delta="/tmp")
        new = adapter._turns[thread_id] = _active_turn(new_events, "turn-2", "request-2")
        await _notify(adapter, "turn/completed", turn=terminal)
        await _notify(adapter, "item/completed", turnId=old_run_id, item={**item, "exitCode": 0})
        await _notify(adapter, "item/agentMessage/delta", turnId=old_run_id, delta="late text")
        await _notify(adapter, "item/agentMessage/delta", turnId=new.run_id, delta="current text")

        assert [event["type"] for event in old_events] == [
            "ToolCallUpdate", terminal_type, "ToolCallUpdate", "ToolCallUpdate", "TextDelta",
        ]
        assert all({key: event[key] for key in EVENT_IDS} == EVENT_IDS for event in old_events)
        assert old_events[2]["deltaOutput"] == "/tmp"
        assert old_events[3]["status"] == "completed"
        assert old_events[3]["callId"] == old_events[0]["callId"] == "cmd-1"
        assert old_events[2]["title"] == old_events[3]["title"] == "pwd"
        assert old_events[4]["text"] == "late text"
        assert new_events == [{
            "type": "TextDelta", "text": "current text", "sessionId": thread_id,
            "runId": "turn-2", "requestId": "request-2",
        }]
        assert not new.done.done()

    asyncio.run(run())


def test_settled_turn_expires_after_thirty_minutes_without_a_frame(tmp_path, monkeypatch):
    now = 0.0
    monkeypatch.setattr(codex, "time", SimpleNamespace(monotonic=lambda: now))

    async def run():
        nonlocal now
        adapter = CodexAdapter((tmp_path,))
        events = []
        thread_id, run_id = EVENT_IDS["sessionId"], EVENT_IDS["runId"]
        adapter._turns[thread_id] = _active_turn(events)
        await _notify(adapter, "turn/completed", turn={"id": run_id})
        del adapter._turns[thread_id]

        for now in (1799, 3598, 5399):
            await _notify(adapter, "item/agentMessage/delta", turnId=run_id, delta=str(now))

        assert [event["text"] for event in events[1:]] == ["1799", "3598"]
        assert not adapter._settled_turns

    asyncio.run(run())


def test_settled_turn_limit_evicts_least_recently_active(tmp_path):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        events = []
        thread_id = EVENT_IDS["sessionId"]

        async def complete(run_id):
            adapter._turns[thread_id] = _active_turn(events, run_id)
            await _notify(adapter, "turn/completed", turn={"id": run_id})
            del adapter._turns[thread_id]

        for i in range(50):
            await complete(f"t{i}")
        await _notify(adapter, "item/agentMessage/delta", turnId="t0", delta="refresh oldest turn")
        await complete("t50")
        await _notify(adapter, "item/agentMessage/delta", turnId="t1", delta="evicted turn")
        await _notify(adapter, "item/agentMessage/delta", turnId="t0", delta="kept turn")

        assert len(adapter._settled_turns) == 50
        assert (thread_id, "t1") not in adapter._settled_turns
        assert [event["text"] for event in events if event["type"] == "TextDelta"] == [
            "refresh oldest turn", "kept turn",
        ]

    asyncio.run(run())


def test_cancel_clears_only_its_thread_and_close_clears_all(tmp_path):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        events, other_events = [], []
        thread_id, run_id = EVENT_IDS["sessionId"], EVENT_IDS["runId"]
        for sid, sink in ((thread_id, events), ("other", other_events)):
            adapter._turns[sid] = _active_turn(sink)
            await _notify(adapter, "turn/completed", thread_id=sid, turn={"id": run_id})
            del adapter._turns[sid]

        adapter._proc = AsyncMock()
        active = adapter._turns[thread_id] = _active_turn(events, "turn-2", "request-2")
        await adapter.cancel(session_id=thread_id, run_id=active.run_id)
        adapter._proc.call.assert_awaited_once_with("turn/interrupt", {"threadId": thread_id, "turnId": "turn-2"})
        await _notify(adapter, "turn/completed", turn={"id": active.run_id, "status": "interrupted"})
        await _notify(adapter, "item/agentMessage/delta", turnId=run_id, delta="cancelled thread")
        await _notify(adapter, "item/agentMessage/delta", turnId=active.run_id, delta="interrupted turn")
        await _notify(adapter, "item/agentMessage/delta", thread_id="other", turnId=run_id, delta="other thread")
        assert [event["type"] for event in events] == ["Completed", "Failed"]
        assert other_events[-1]["text"] == "other thread"

        proc = adapter._proc
        await adapter.close()
        proc.stop.assert_awaited_once()
        assert not adapter._settled_turns

    asyncio.run(run())
