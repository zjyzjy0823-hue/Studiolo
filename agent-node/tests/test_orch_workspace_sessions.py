"""Node reads the existing journal and episode log without starting a provider."""
import asyncio
from uuid import uuid4

from agent_node.session_events import EventStore, SessionEventLog
from agent_node.worktree import project_identity
from test_orch_worktree import Harness, frame, git, repo  # noqa: F401


def test_owned_session_excerpt_after_daemon_restart(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    h = Harness(cwd, tmp_path)
    git(cwd, "remote", "add", "origin", "https://example.test/fixture/session-recovery.git")
    operation_id = str(uuid4())
    req = frame(cwd, sha, "fixture prompt", dispatchId=operation_id, operationId=operation_id,
                requestId=operation_id, deliveryFence=1, devWorkspaceId=str(uuid4()), workspaceGeneration=4,
                checkoutId=str(uuid4()), workspaceRepoKey=project_identity(cwd, h.config.allowed_roots)["projectKey"])
    log_path = tmp_path / "isolated-events.sqlite"

    async def run():
        with EventStore(log_path) as store:
            daemon = h.daemon()
            daemon._session_event_log = SessionEventLog(store)
            await h.dispatch(daemon, req)
            await daemon._orch_dispatcher.finish_reports()
            receipt = h.ack(req)
            assert receipt["ok"]
            initial_epoch = store.epoch()
            expected = {key: (req | receipt)[key] for key in (
                "operationId", "devWorkspaceId", "workspaceGeneration", "checkoutId", "workspaceRepoKey",
                "worktreeId", "sessionId", "provider",
            )}
            resumed = h.daemon()
            resumed._session_event_log = SessionEventLog(store)
            # Prove the original log is used even if the daemon's current epoch
            # was bumped for another session. Restart here stops no real model.
            store.bump_epoch("test restart")
            requests, frames = list(h.requests), len(h.frames)

            async def read(payload, node_id=h.node_id):
                rpc = str(uuid4())
                await resumed.handle_command(h.socket, {"type": "orch.session.read", "_rpcId": rpc, **payload}, node_id=node_id)
                result = h.frames[-1]
                assert result["type"] == "SessionReplayResult" and result["_rpcId"] == rpc
                return result["result"]

            result = await read(expected)
            assert result["ok"] is True and result["binding"] == expected
            assert result["epoch"] == initial_epoch and result["lastSeq"] > 0
            assert result["messages"] == [{"role": "user", "text": "fixture prompt"}]
            for key, invalid in [("workspaceGeneration", 5), ("worktreeId", str(uuid4())),
                                 ("checkoutId", str(uuid4())), ("sessionId", "unrelated"), ("provider", "hermes")]:
                rejected = await read({**expected, key: invalid})
                assert rejected == {"ok": False, "code": "workspace_session_not_recorded"}
            assert (await read(expected, str(uuid4())))["ok"] is False
            assert resumed._ws is None  # Replaying history cannot claim the daemon's active control socket.
            assert h.requests == requests
            assert all(f["type"] == "SessionReplayResult" for f in h.frames[frames:])
            # An actual second origin in the same provider/ID stream makes it ambiguous.
            resumed._session_event_log.record({"type": "SessionOpened", "sessionId": expected["sessionId"],
                                               "provider": "codex", "dispatchId": str(uuid4())})
            assert (await read(expected))["ok"] is False

    asyncio.run(run())
    assert h.adapter.open_orch_session.await_count == h.adapter.send_prompt.await_count == 1
    assert (cwd / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"
    assert git(cwd, "status", "--porcelain=v1") == ""


def test_no_journal_created_in_read_only_recovery(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, _ = repo
    h = Harness(cwd, tmp_path)
    daemon = h.daemon()
    journal = daemon._orch_dispatcher._journal
    assert journal.read("test-scope", str(uuid4())) is None
    assert not journal.path.exists()
