import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon, SessionStream
from agent_node.session_events import EventStore, SessionEventLog


@pytest.mark.parametrize("case", [
    "eligible", "cold-start", "first-turn", "small-baseline", "small-delta", "small-ratio",
    "model-change", "capacity-change", "estimate-change", "manual-cooldown", "manual-after-cooldown",
    "compacting", "authoritative", "other-provider",
])
def test_context_drop_requires_all_inference_guards(tmp_path, case):
    async def run():
        provider = "hermes" if case == "other-provider" else "antigravity"
        sid = "session"
        scoped = {"provider": provider, "sessionId": sid}
        config = NodeConfig("http://127.0.0.1:8000", "node-token", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        adapter = SimpleNamespace(compact_session=AsyncMock(return_value={"supported": True}))
        daemon = AgentNodeDaemon(config, adapters={provider: adapter}, staging_dir=tmp_path)
        ws = AsyncMock()
        stream = SessionStream()
        with EventStore(tmp_path / "events.sqlite") as store:
            daemon._session_event_log = SessionEventLog(store)

            async def send(kind, run_id, **fields):
                await daemon._send_ws(ws, {"type": kind, "runId": run_id, **scoped, **fields}, stream=stream)

            async def usage(run_id, used, *, model="model-a", capacity=200_000, source="reported"):
                await send("ContextUsage", run_id, contextUsage={
                    "usedTokens": used, "capacityTokens": capacity, "source": source,
                }, currentModel=model)

            await send("Accepted", "first")
            before, after = {
                "small-baseline": (23_999, 0),
                "small-delta": (25_000, 9_001),
                "small-ratio": (100_000, 71_000),
            }.get(case, (142_000, 48_000))
            if case != "cold-start":
                await usage("first", before)
            if case in ("manual-cooldown", "manual-after-cooldown"):
                await daemon.handle_command(ws, {"type": "session.compact", "requestId": "manual", **scoped})
                adapter.compact_session.assert_awaited_once_with(session_id=sid)
                if case == "manual-after-cooldown":
                    daemon._compaction_usage[provider, sid].last_manual_compact_at = time.monotonic() - 16
            run_id = "first" if case == "first-turn" else "second"
            if run_id == "second":
                await send("Accepted", run_id)
            if case == "compacting":
                daemon._compacting_sessions.add((provider, sid))
            if case == "authoritative":
                await send("SessionCompacted", run_id, messageId="sys-cmp-authoritative",
                           systemEvent={"kind": "compacted", "at": 1000, "detail": {}})
            await usage(run_id, after, model="model-b" if case == "model-change" else "model-a",
                        capacity=300_000 if case == "capacity-change" else 200_000,
                        source="estimated" if case == "estimate-change" else "reported")
            inferred = [event for _, event in stream.events
                        if event.get("systemEvent", {}).get("detail", {}).get("inferred")]
            if case in ("eligible", "manual-after-cooldown"):
                [event] = inferred
                assert event["messageId"] == "sys-cmp-turn-second"
                assert event["systemEvent"]["detail"] == {
                    "inferred": True, "beforeTokens": 142_000, "afterTokens": 48_000, "capacityTokens": 200_000,
                }
                assert event["sequence"] == stream.sequence
                assert json.loads(ws.send.await_args.args[0]) == event
                assert store.snapshot(sid, daemon._session_event_log.epoch).messages[-1]["id"] == event["messageId"]
                await usage(run_id, before)
                await usage(run_id, after)
                assert sum(frame.get("messageId") == event["messageId"] for _, frame in stream.events) == 1
            else:
                assert inferred == []

    asyncio.run(run())


@pytest.mark.parametrize("case", ["usage", "snapshot", "expired", "different-run"])
def test_authoritative_compaction_backfills_once_and_updates_the_stored_event(tmp_path, case):
    async def run():
        sid = "session"
        scope = {"provider": "hermes", "sessionId": sid}
        usage = {"usedTokens": 48_000, "capacityTokens": 200_000}
        adapter = SimpleNamespace(get_context_usage=AsyncMock(return_value=usage))
        config = NodeConfig("http://127.0.0.1:8000", "node-token", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        daemon = AgentNodeDaemon(config, adapters={"hermes": adapter}, staging_dir=tmp_path)
        ws = AsyncMock()
        detail = {"summary": "Saved", "beforeTokens": 142_000}
        boundary = {"type": "SessionCompacted", "runId": "run", "messageId": "sys-cmp-42",
                    "systemEvent": {"kind": "compacted", "at": 120_000, "detail": detail}, **scope}
        with EventStore(tmp_path / "events.sqlite") as store:
            daemon._session_event_log = log = SessionEventLog(store)
            await daemon._send_ws(ws, boundary)
            [original] = store.events_since(sid, log.epoch, 0)
            usage_frame = {"type": "ContextUsage", "runId": "run", "contextUsage": usage, **scope}
            await daemon._send_ws(ws, {**usage_frame, "contextUsage": {**usage, "usedTokens": 142_000}})
            assert store.events_since(sid, log.epoch, 0) == [original]

            if case == "snapshot":
                await daemon.handle_command(ws, {"type": "session.context.read", "requestId": "read", **scope})
                adapter.get_context_usage.assert_awaited_once_with(session_id=sid)
                assert json.loads(ws.send.await_args_list[-2].args[0]) == {
                    "type": "ContextSnapshot", "requestId": "read", "runId": "run", "contextUsage": usage, **scope,
                }
            else:
                if case == "expired":
                    daemon._compaction_usage["hermes", sid].last_authoritative_at = time.monotonic() - 31
                if case == "different-run":
                    usage_frame["runId"] = "other"
                await daemon._send_ws(ws, usage_frame)
            await daemon._send_ws(ws, usage_frame)

            frames = [json.loads(call.args[0]) for call in ws.send.await_args_list]
            compacted = [frame for frame in frames if frame["type"] == "SessionCompacted"]
            [recorded] = store.events_since(sid, log.epoch, 0)
            if case in ("expired", "different-run"):
                assert compacted == [boundary]
                assert recorded == original
            else:
                assert len(compacted) == 2 and compacted[0] == boundary
                backfill = compacted[1]
                assert backfill["messageId"] == boundary["messageId"] and backfill["runId"] == "run"
                event = {**boundary["systemEvent"], "detail": {**detail, "afterTokens": 48_000, "capacityTokens": 200_000}}
                assert backfill["systemEvent"] == event
                assert recorded == {**original, "payload": {"messageId": boundary["messageId"], "systemEvent": event}}
                assert store.snapshot(sid, log.epoch).messages[0]["systemEvents"] == [event]

    asyncio.run(run())
