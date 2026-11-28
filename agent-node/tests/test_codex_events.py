"""Codex notification mapping without launching an app server."""

import asyncio
import logging

import pytest

from agent_node.adapters.codex import ActiveTurn, CodexAdapter


EVENT_IDS = {"sessionId": "thread-1", "runId": "turn-1", "requestId": "request-1"}
SUMMARY_DELTA = "item/reasoning/summaryTextDelta"
TEXT_DELTA = "item/reasoning/textDelta"
MCP_PROGRESS = "item/mcpToolCall/progress"
PATCH_UPDATED = "item/fileChange/patchUpdated"
PLAN_DELTA = "item/plan/delta"
PLAN_UPDATED = "turn/plan/updated"


async def _dispatch(tmp_path, *notifications):
    adapter = CodexAdapter((tmp_path,))
    events = []

    async def emit(event):
        events.append(event)

    async def approve(*_args):
        pytest.fail("An event notification should not request approval")

    active = ActiveTurn(
        request_id=EVENT_IDS["requestId"],
        model="demo",
        emit=emit,
        approve=approve,
        done=asyncio.get_running_loop().create_future(),
        run_id=EVENT_IDS["runId"],
    )
    for method, params in notifications:
        await adapter._dispatch_notification(
            EVENT_IDS["sessionId"], active, method, {"turnId": active.run_id, **params},
        )
    return events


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
