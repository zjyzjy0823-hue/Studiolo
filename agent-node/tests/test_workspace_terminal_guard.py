"""Managed terminal IDs and registered paths cannot use the legacy terminal path."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


def test_managed_terminal_does_not_accept_legacy_open_input_or_control(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    worktree = tmp_path / ".git" / "studiolo-orch" / "fixture"
    worktree.mkdir(parents=True)
    config = NodeConfig("http://127.0.0.1:9000", "fixture-no-network", (tmp_path,),
                        direct=DirectTransferConfig(enabled=False))
    node = AgentNodeDaemon(config, adapters={"codex": Mock()}, staging_dir=tmp_path / "node-state")
    socket = Mock(send=AsyncMock())
    node_id, operation_id = str(uuid4()), str(uuid4())
    journal = node._orch_dispatcher._journal
    scope = node._orch_dispatcher._scope(node_id)
    assert journal.reserve(scope, operation_id, "synthetic-fingerprint")[0] == "new"
    assert journal.update(scope, operation_id, "preparing", "ready", {
        "devWorkspaceId": str(uuid4()), "sessionId": "fixture-registered", "cwd": str(worktree),
    })
    terminal = Mock(
        is_controlled=Mock(return_value=True),
        open_terminal=AsyncMock(return_value={"terminalId": "term-00000000", "sessionId": "ordinary", "pty": True}),
        send_input=AsyncMock(), send_signal=AsyncMock(), resize_terminal=Mock(), close_terminal=AsyncMock(),
    )
    node.terminal_manager = terminal

    async def call(command, **params):
        await node.handle_command(socket, {"type": command, "provider": "codex", "requestId": str(uuid4()), **params},
                                  node_id=node_id)
        return json.loads(socket.send.await_args.args[0])

    async def run():
        for action, extras in [
            ("terminal.input", {"data": "should not be written"}),
            ("terminal.signal", {"signal": "SIGINT"}),
            ("terminal.resize", {"cols": 95, "rows": 25}),
            ("terminal.close", {}),
        ]:
            result = await call(action, terminalId="term-11111111", sessionId="fixture-registered", **extras)
            assert result["type"] == "Failed" and "控制租约" in result["message"], result
        assert (await call("terminal.open", cwd=str(worktree), sessionId=""))["type"] == "Failed"
        assert (await call("terminal.open", cwd=str(ordinary), sessionId="fixture-registered"))["type"] == "Failed"
        terminal.open_terminal.assert_not_awaited()
        terminal.send_input.assert_not_awaited()
        terminal.send_signal.assert_not_awaited()
        terminal.resize_terminal.assert_not_called()
        terminal.close_terminal.assert_not_awaited()
        result = await call("terminal.open", cwd=str(ordinary), sessionId="ordinary")
        assert result["type"] == "TerminalOpened"
        terminal.open_terminal.assert_awaited_once()

    asyncio.run(run())


def test_private_output_requires_current_core_capability_and_matching_log_epoch(tmp_path):
    from agent_node.workspace_control import PRIVATE_OUTPUT_V1, WorkspaceTerminalControl

    emitted = AsyncMock()
    log = Mock()
    log.store.current_epoch.return_value = "current"
    controller = WorkspaceTerminalControl(Mock(), Mock(), Mock(), lambda: log, emitted)
    ws = object()
    node, conn = str(uuid4()), str(uuid4())
    binding = {"devWorkspaceId": str(uuid4()), "operationId": str(uuid4()), "workspaceGeneration": 1,
               "checkoutId": str(uuid4()), "provider": "fixture"}
    item = {"type": "TerminalOutput", "terminalId": "term-" + "a" * 32, "sessionId": "fixture", "data": "hello"}

    async def run():
        controller.connect(ws, node, conn, ["session.events.v1"])
        await controller._send_event(binding, "current", item)
        emitted.assert_not_awaited()
        controller.connect(ws, node, conn, [PRIVATE_OUTPUT_V1])
        await controller._send_event(binding, "old", item)
        emitted.assert_not_awaited()
        await controller._send_event(binding, "current", item)
        assert emitted.await_args.args[0]["checkoutId"] == binding["checkoutId"]
        assert emitted.await_args.args[0]["nodeEpoch"] == "current"
        controller.disconnect(ws)
        await controller._send_event(binding, "current", item)
        assert emitted.await_count == 1

    asyncio.run(run())
