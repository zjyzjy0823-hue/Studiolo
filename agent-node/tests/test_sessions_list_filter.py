import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "0")
    config = NodeConfig("https://core.example", "test-token", (tmp_path,), DirectTransferConfig(enabled=False))
    orch = {"sessionId": "orch", "title": "[orch:12345678/build] Build", "cwd": str(tmp_path)}
    regular = {"sessionId": "regular", "title": "Inspect [orch: prefix", "cwd": str(tmp_path)}
    adapter = Mock(
        list_sessions=AsyncMock(return_value=[orch, regular]),
        open_session=AsyncMock(return_value=orch),
    )
    daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path / "stage")
    return daemon, adapter, Mock(send=AsyncMock())


def command(node, command_type, **fields):
    daemon, _, ws = node
    asyncio.run(daemon.handle_command(ws, {"type": command_type, "provider": "codex", **fields}))
    return json.loads(ws.send.await_args.args[0])


@pytest.mark.parametrize("options", [{}, {"includeOrch": False}, {"includeOrch": "true"}, {"includeOrch": 1}])
def test_sessions_list_filters_without_fetching_more(node, options):
    _, adapter, _ = node
    snapshot = command(node, "sessions.list", page=2, limit=2, **options)

    assert snapshot["type"] == "SessionsSnapshot"
    assert [row["sessionId"] for row in snapshot["sessions"]] == ["regular"]
    adapter.list_sessions.assert_awaited_once_with(page=2, limit=2)


def test_sessions_list_can_include_orch_sessions(node):
    snapshot = command(node, "sessions.list", includeOrch=True)

    assert [row["sessionId"] for row in snapshot["sessions"]] == ["orch", "regular"]


def test_sessions_list_does_not_cache_filtered_cwd(node, tmp_path):
    daemon, _, _ = node
    command(node, "sessions.list")

    assert daemon._session_cwds == {("codex", "regular"): tmp_path.resolve()}


def test_session_open_can_open_filtered_session_by_id(node, tmp_path):
    _, adapter, _ = node
    command(node, "sessions.list")
    opened = command(node, "session.open", sessionId="orch")

    assert opened["type"] == "SessionOpened"
    assert opened["sessionId"] == "orch"
    assert opened["title"].startswith("[orch:")
    adapter.open_session.assert_awaited_once_with(cwd=str(tmp_path), session_id="orch", use_worktree=False)
