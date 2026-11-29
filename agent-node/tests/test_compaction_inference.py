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
