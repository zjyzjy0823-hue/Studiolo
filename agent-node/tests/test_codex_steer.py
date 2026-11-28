import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent_node.adapters import codex
from agent_node.adapters.base import AdapterProbe
from agent_node.adapters.codex import ActiveTurn, CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError, StdioJsonRpcProcess
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


def add_turn(adapter, *, run_id="turn-1"):
    turn = ActiveTurn("prompt-1", "", AsyncMock(), AsyncMock(),
                      asyncio.get_running_loop().create_future(), run_id=run_id)
    adapter._turns["thread-1"] = turn
    return turn


def test_codex_steer_sends_text_to_active_turn(tmp_path, monkeypatch):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        add_turn(adapter)
        proc = Mock(spec=StdioJsonRpcProcess)
        monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=proc))

        assert await adapter.steer(session_id="thread-1", text="Shorten this") is True
        proc.call.assert_awaited_once_with("turn/steer", {
            "threadId": "thread-1",
            "expectedTurnId": "turn-1",
            "input": [{"type": "text", "text": "Shorten this"}],
        })

    asyncio.run(run())


@pytest.mark.parametrize("state", ["absent", "done", "no_run_id"])
def test_codex_steer_without_steerable_turn_skips_rpc(tmp_path, monkeypatch, state):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        ensure_proc = AsyncMock()
        monkeypatch.setattr(adapter, "_ensure_proc", ensure_proc)
        if state == "done":
            add_turn(adapter).done.set_result(None)
        elif state == "no_run_id":
            add_turn(adapter, run_id="")

        assert await adapter.steer(session_id="thread-1", text="Shorten this") is False
        ensure_proc.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("version, status", [
    ("codex-cli 0.148.0", "unavailable"),
    ("codex-cli 0.149.0", "ready"),
    ("codex-cli 0.171.0", "ready"),
    ("detected", "ready"),
])
def test_codex_probe_preserves_version_and_advertises_steer(tmp_path, monkeypatch, version, status):
    def probe_cli_binary(provider, command, capabilities):
        assert (provider, command) == ("codex", "custom-codex")
        return AdapterProbe(provider, version, "ready", capabilities)

    monkeypatch.setattr(codex, "probe_cli_binary", probe_cli_binary)
    probe = asyncio.run(CodexAdapter((tmp_path,), command="custom-codex").probe())

    assert (probe.version, probe.status) == (version, status)
    assert probe.capabilities == (
        "chat", "history", "approval", "worktree", "models", "read-only", "files", "diff",
        "checkpoints", "todos", "subscription-quota", "context-compact", "steer", "mcp",
    )


def test_codex_initialize_timeout_retires_process_and_allows_retry(tmp_path, monkeypatch):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        proc = Mock(spec=StdioJsonRpcProcess, started=False)
        proc.start.return_value = True
        proc.call.side_effect = TimeoutError
        adapter._proc = proc

        async def stop():
            assert adapter._init_lock.locked()

        proc.stop.side_effect = stop
        with pytest.raises(RuntimeError, match="^Codex app-server initialize timed out$"):
            await adapter._ensure_proc()

        assert proc.call.await_args.args[0] == "initialize"
        assert proc.call.await_args.kwargs["timeout"] == 30.0
        proc.stop.assert_awaited_once_with()
        proc.notify.assert_not_awaited()
        assert adapter._proc is None
        assert adapter._initialized is False

        fresh_proc = Mock(spec=StdioJsonRpcProcess, started=False)
        fresh_proc.start.return_value = True
        monkeypatch.setattr(codex, "StdioJsonRpcProcess", Mock(return_value=fresh_proc))
        assert await adapter._ensure_proc() is fresh_proc
        fresh_proc.call.assert_awaited_once()
        fresh_proc.notify.assert_awaited_once_with("initialized")
        assert adapter._initialized is True

    asyncio.run(run())


@pytest.mark.parametrize("message", ["Already initialized", "App server is ALREADY INITIALIZED"])
def test_codex_initialize_accepts_already_initialized(tmp_path, message):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        proc = Mock(spec=StdioJsonRpcProcess, started=False)
        proc.start.side_effect = [True, False]
        proc.call.side_effect = JsonRpcError(-32600, message)
        adapter._proc = proc

        assert await asyncio.gather(adapter._ensure_proc(), adapter._ensure_proc()) == [proc, proc]
        proc.call.assert_awaited_once()
        proc.notify.assert_awaited_once_with("initialized")
        proc.stop.assert_not_awaited()
        assert adapter._initialized is True

    asyncio.run(run())


def test_codex_initialize_propagates_other_rpc_errors(tmp_path):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        proc = Mock(spec=StdioJsonRpcProcess, started=False)
        proc.call.side_effect = JsonRpcError(-32600, "Invalid initialize parameters")
        adapter._proc = proc

        with pytest.raises(JsonRpcError, match="Invalid initialize parameters"):
            await adapter._ensure_proc()
        proc.notify.assert_not_awaited()
        assert adapter._initialized is False

    asyncio.run(run())


@pytest.mark.parametrize("local_active, upstream_error, event_type, code", [
    (True, None, "SteerAccepted", ""),
    (True, JsonRpcError(-32600, "Turn ID mismatch"), "SteerRejected", "failed"),
    (False, None, "SteerRejected", "idle"),
])
def test_daemon_codex_steer(tmp_path, monkeypatch, local_active, upstream_error, event_type, code):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        add_turn(adapter)
        proc = Mock(spec=StdioJsonRpcProcess)
        proc.call.side_effect = upstream_error
        monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=proc))
        steer_external = AsyncMock(return_value=True)
        monkeypatch.setattr(adapter, "steer_external", steer_external, raising=False)
        config = NodeConfig("http://127.0.0.1:8000", "sn_live_test", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path)
        if local_active:
            daemon._active_runs.add(("codex", "thread-1"))

        ws = AsyncMock()
        await daemon.handle_command(ws, {
            "type": "prompt.steer", "provider": "codex", "sessionId": "thread-1",
            "requestId": "steer-1", "text": "Shorten this",
        })

        ws.send.assert_awaited_once()
        response = json.loads(ws.send.await_args.args[0])
        assert (response["type"], response["code"]) == (event_type, code)
        assert (response["sessionId"], response["requestId"]) == ("thread-1", "steer-1")
        steer_external.assert_not_awaited()
        if local_active:
            proc.call.assert_awaited_once()
        else:
            proc.call.assert_not_awaited()
        if upstream_error is not None:
            assert response["message"] == str(upstream_error)

    asyncio.run(run())
