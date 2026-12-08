"""Isolation checks at the real OpenCode adapter's HTTP/SSE boundary."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.opencode import OpenCodeAdapter, UnsupportedProtocol


SESSION = "ses-orch_fixture"
ORIGIN = "http://127.0.0.1:4096"
OPEN = "/api/session"
READ = f"{OPEN}/{SESSION}"
PROMPT = f"{READ}/prompt"
REJECTION = (PermissionError, UnsupportedProtocol, ValueError)


def make_adapter(root, respond, *, origin=ORIGIN):
    return OpenCodeAdapter((root,), serve_url=origin, transport=httpx.MockTransport(respond))


def metadata(directory, *, sid=SESSION):
    return {"id": sid, "location": {"directory": str(directory)}}


PIN = {"providerID": "opencode-go", "id": "deepseek-v4.1-flash"}


def inbox_id(sid):
    return f"msg_{sid}"


def receipt(sid=SESSION):
    return httpx.Response(200, json={"data": {"id": inbox_id(sid), "type": "user", "sessionID": sid}})


def persisted(sid=SESSION):
    return httpx.Response(200, json={"data": [
        {"type": "idle", "outcome": "succeeded", "id": f"msg_idle_{sid}"},
        {"type": "assistant", "id": f"msg_answer_{sid}", "content": [], "time": {"completed": 1}},
        {"type": "user", "id": inbox_id(sid)},
    ]})


def completion_events(sid):
    return [
        {"type": "session.inbox.delivered", "data": {"sessionID": sid, "inboxID": inbox_id(sid)}},
        {"type": "session.execution.succeeded", "data": {"sessionID": sid}},
    ]


def completed(*sessions):
    events = [e for sid in sessions or (SESSION,) for e in completion_events(sid)]
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          text="".join(f"data: {json.dumps(e)}\n\n" for e in events))


async def send(adapter, cwd, emit):
    await adapter.send_prompt(session_id=SESSION, text="fixture task", request_id="test-turn",
                              emit=emit, request_approval=AsyncMock(),
                              options={"_orchWorktreeCwd": str(cwd)})


def test_open_and_send_use_verified_session_and_query_directory(tmp_path):
    checkout = tmp_path / "checkout with spaces 审"
    checkout.mkdir()
    calls = []
    prompted = False
    emitted = []

    def respond(request):
        nonlocal prompted
        path = request.url.path
        calls.append((request.method, path))
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if (request.method, path) == ("POST", OPEN):
            assert json.loads(request.content)["location"]["directory"] == str(checkout)
            return httpx.Response(200, json={"data": metadata(checkout)})
        if (request.method, path) == ("GET", READ):
            assert "location[directory]" not in request.url.params
            assert "x-opencode-directory" not in request.headers
            return httpx.Response(200, json={"data": metadata(checkout)})
        if path == "/api/event":
            return completed()
        if (request.method, path) == ("GET", f"{READ}/message"):
            return persisted()
        if (request.method, path) == ("POST", PROMPT):
            assert request.url.params["location[directory]"] == str(checkout)
            assert json.loads(request.content) == {"text": "fixture task"}
            assert not emitted
            prompted = True
            return receipt()
        pytest.fail(f"Unexpected HTTP route: {request.method} {path}")

    async def emit(frame):
        assert prompted
        emitted.append(frame["type"])

    async def main():
        adapter = make_adapter(tmp_path, respond)
        result = await adapter.open_orch_session(cwd=str(checkout))
        assert (result["sessionId"], Path(result["cwd"])) == (SESSION, checkout)
        assert ("GET", READ) in calls[calls.index(("POST", OPEN)) + 1:]
        open_end = len(calls)
        # A Node journal can pass the saved directory to a new adapter process.
        await send(make_adapter(tmp_path, respond), checkout, emit)
        assert ("GET", READ) in calls[open_end:calls.index(("POST", PROMPT))]

    asyncio.run(main())
    assert emitted == ["Accepted", "Completed"]


@pytest.mark.parametrize("fault", ["create_without_id", "malformed_id", "create_wrong_cwd", "bare_cwd",
                                   "conflicting_cwd", "read_wrong_cwd", "read_wrong_id", "read_missing"])
def test_open_rejects_unattested_workspace(tmp_path, fault):
    checkout, other = tmp_path / "checkout", tmp_path / "other"
    checkout.mkdir()
    other.mkdir()
    opened, read = metadata(checkout), metadata(checkout)
    if fault == "create_without_id":
        opened.pop("id")
    elif fault == "malformed_id":
        opened["id"] = "../wrong"
    elif fault == "create_wrong_cwd":
        opened = metadata(other)
    elif fault == "bare_cwd":
        opened = {"id": SESSION, "directory": str(checkout)}
    elif fault == "conflicting_cwd":
        opened["directory"] = str(other)
    elif fault == "read_wrong_cwd":
        read = metadata(other)
    elif fault == "read_wrong_id":
        read["id"] = "ses-not-the-created-one"
    elif fault == "read_missing":
        read = None

    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if (request.method, path) == ("POST", OPEN):
            return httpx.Response(200, json=opened)
        if (request.method, path) == ("GET", READ):
            return httpx.Response(200, json=read) if read else httpx.Response(404)
        pytest.fail(f"Unexpected route: {request.method} {path}")

    with pytest.raises(REJECTION):
        asyncio.run(make_adapter(tmp_path, respond).open_orch_session(cwd=str(checkout)))


@pytest.mark.parametrize("fault", ["another_allowed_checkout", "missing_directory", "missing_id"])
def test_saved_session_drift_cannot_submit_prompt(tmp_path, fault):
    checkout, other = tmp_path / "checkout", tmp_path / "other"
    checkout.mkdir()
    other.mkdir()
    row = metadata(other if fault == "another_allowed_checkout" else checkout)
    if fault == "missing_directory":
        del row["location"]
    elif fault == "missing_id":
        del row["id"]

    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if (request.method, path) == ("GET", READ):
            return httpx.Response(200, json=row)
        pytest.fail(f"Drifted session reached unexpected route: {request.method} {path}")

    emit = AsyncMock()
    with pytest.raises(REJECTION):
        asyncio.run(send(make_adapter(tmp_path, respond), checkout, emit))
    emit.assert_not_awaited()


def test_upstream_prompt_rejection_is_not_reported_as_accepted(tmp_path):
    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if path == READ:
            return httpx.Response(200, json=metadata(tmp_path))
        if path == "/api/event":
            return completed()
        if path == PROMPT:
            return httpx.Response(403)
        pytest.fail(f"Unexpected route: {request.method} {path}")

    emit = AsyncMock()
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(send(make_adapter(tmp_path, respond), tmp_path, emit))
    emit.assert_not_awaited()


@pytest.mark.parametrize("origin", ["http://localhost:4096", "https://opencode.example"])
def test_non_numeric_loopback_cannot_use_orchestration(tmp_path, origin):
    def respond(request):
        pytest.fail(f"An ineligible endpoint received an isolated request: {request.url.path}")

    adapter = make_adapter(tmp_path, respond, origin=origin)
    assert not adapter.supports_orch_worktree
    with pytest.raises(REJECTION):
        asyncio.run(adapter.open_orch_session(cwd=str(tmp_path)))


def test_v1_never_receives_isolated_session_create_or_prompt(tmp_path):
    def respond(request):
        assert (request.method, request.url.path) == ("GET", "/api/info")
        return httpx.Response(404)

    async def run():
        adapter = make_adapter(tmp_path, respond)
        await adapter.probe()
        assert not adapter.supports_orch_worktree
        with pytest.raises(REJECTION):
            await adapter.open_orch_session(cwd=str(tmp_path))
        with pytest.raises(REJECTION):
            await send(adapter, tmp_path, AsyncMock())

    asyncio.run(run())


def test_direct_chat_preserves_unbound_location_compatibility(tmp_path):
    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if path == READ:
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        if path == "/api/event":
            return completed()
        if path == f"{READ}/message":
            return persisted()
        if path == PROMPT:
            assert "location[directory]" not in request.url.params
            return receipt()
        pytest.fail(f"Unexpected route: {request.method} {path}")

    async def run():
        adapter = make_adapter(tmp_path, respond, origin="https://configured-opencode.example")
        emit = AsyncMock()
        await adapter.send_prompt(session_id=SESSION, text="manual", request_id="direct-turn",
                                  emit=emit, request_approval=AsyncMock())
        assert [entry.args[0]["type"] for entry in emit.await_args_list] == ["Accepted", "Completed"]

    asyncio.run(run())


def test_node_pins_two_real_worktrees_through_opencode_and_replays_receipt(tmp_path, monkeypatch):
    from uuid import uuid4

    from agent_node.config import DirectTransferConfig, NodeConfig
    from agent_node.daemon import AgentNodeDaemon
    from test_orch_worktree import frame, git

    checkout = tmp_path / "source"
    checkout.mkdir()
    git(checkout, "init", "-q")
    filename = "shared.txt"
    (checkout / filename).write_text("ORIGINAL", encoding="utf-8")
    git(checkout, "add", filename)
    git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
    base = git(checkout, "rev-parse", "HEAD")
    source_index = git(checkout, "write-tree")
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")

    sessions, writes, replies, models = {}, {}, {}, {}
    node_id = str(uuid4())
    config = NodeConfig("http://127.0.0.1:33111", "fixture-only", (checkout,),
                        DirectTransferConfig(enabled=False), orch_dispatch_enabled=True)

    def opencode(request):
        method, path = request.method, request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if method == "POST" and path == OPEN:
            sid = f"ses-{uuid4().hex}"
            directory = Path(json.loads(request.content)["location"]["directory"])
            assert directory != checkout and git(directory, "rev-parse", "HEAD") == base
            sessions[sid] = directory
            return httpx.Response(200, json={"data": metadata(directory, sid=sid)})
        if path == "/api/model":
            assert Path(request.url.params["location[directory]"]) in sessions.values()
            return httpx.Response(200, json={"data": [
                {"providerID": PIN["providerID"], "modelID": PIN["id"]},
            ]})
        if path == "/api/event":
            return completed(*sessions)
        if path.startswith(f"{OPEN}/"):
            sid = path.split("/")[3]
            if method == "GET" and path.endswith("/message"):
                return persisted(sid)
            if method == "GET":
                row = metadata(sessions[sid], sid=sid)
                if sid in models:
                    row["model"] = models[sid]
                return httpx.Response(200, json=row)
            if method == "PATCH":
                return httpx.Response(204)
            if method == "POST" and path.endswith("/model"):
                assert Path(request.url.params["location[directory]"]) == sessions[sid]
                model = json.loads(request.content)["model"]
                assert model == PIN
                models[sid] = model
                return httpx.Response(204)
            if method == "POST" and path.endswith("/prompt"):
                assert models[sid] == PIN
                cwd = sessions[sid]
                assert Path(request.url.params["location[directory]"]) == cwd
                assert (cwd / filename).read_text(encoding="utf-8") == "ORIGINAL"
                text = json.loads(request.content)["text"]
                (cwd / filename).write_text(text, encoding="utf-8")
                assert text not in writes
                writes[text] = cwd
                return receipt(sid)
        pytest.fail(f"Unexpected OpenCode route: {method} {path}")

    def core(request):
        assert request.method == "POST"
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"started": True})
        assert request.url.path.endswith("/report")
        return httpx.Response(200, json={"changed": True})

    class Socket:
        async def send(self, text):
            event = json.loads(text)
            if event.get("type") == "OrchDispatchResult":
                replies[event["_rpcId"]] = {key: event.get(key)
                                            for key in ("ok", "cwd", "baseSha", "worktreeId", "sessionId")}

    socket = Socket()

    async def make_daemon():
        adapter = make_adapter(checkout, opencode)
        daemon = AgentNodeDaemon(config, adapters={"opencode": adapter}, staging_dir=tmp_path / "node-state")
        daemon._orch_dispatcher._transport = httpx.MockTransport(core)
        hello = await daemon.build_hello()
        assert "orch.worktree.v1" in hello["adapters"][0]["capabilities"]
        return daemon

    async def main():
        a, b = (
            frame(checkout, base, label, provider="opencode", model=f"{PIN['providerID']}/{PIN['id']}")
            for label in ("ALPHA", "BRAVO")
        )
        daemon = await make_daemon()
        await asyncio.gather(*(daemon.handle_command(socket, job, node_id=node_id) for job in (a, b)))
        await daemon._orch_dispatcher.finish_reports()
        retry = {**a, "_rpcId": str(uuid4())}
        restarted = await make_daemon()
        await restarted.handle_command(socket, retry, node_id=node_id)
        await restarted._orch_dispatcher.finish_reports()
        assert replies[retry["_rpcId"]] == replies[a["_rpcId"]]
        for job in (a, b):
            receipt = replies[job["_rpcId"]]
            assert receipt["ok"] and receipt["baseSha"] == base and receipt["worktreeId"] == job["dispatchId"]
            assert Path(receipt["cwd"]) == writes[job["prompt"]]

    asyncio.run(main())
    assert len(sessions) == len(set(writes.values())) == 2
    assert (checkout / filename).read_text(encoding="utf-8") == "ORIGINAL"
    assert git(checkout, "rev-parse", "HEAD") == base
    assert git(checkout, "write-tree") == source_index
    assert git(checkout, "status", "--porcelain=v1") == ""
    assert sum(line.startswith("worktree ") for line in
               git(checkout, "worktree", "list", "--porcelain").splitlines()) == 3


@pytest.mark.parametrize("competing_scope", [{"workspaceID": "other-workspace"}, {"parentID": "ses-parent"}])
def test_open_does_not_attest_additional_workspace_or_parent(tmp_path, competing_scope):
    row = metadata(tmp_path)
    for name, value in competing_scope.items():
        (row["location"] if name == "workspaceID" else row)[name] = value

    def respond(request):
        if request.url.path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if request.method == "POST" and request.url.path == OPEN:
            return httpx.Response(200, json=row)
        if request.method == "GET" and request.url.path == READ:
            return httpx.Response(200, json=row)
        pytest.fail(f"Unexpected OpenCode route: {request.method} {request.url.path}")

    with pytest.raises(REJECTION):
        asyncio.run(make_adapter(tmp_path, respond).open_orch_session(cwd=str(tmp_path)))


@pytest.mark.parametrize("result", ["exact", "mismatch", "unavailable", "free_only"])
def test_isolated_prompt_honors_explicit_model_pin_or_never_submits(tmp_path, result):
    provider_id, model_id = PIN["providerID"], PIN["id"]
    calls = []
    pin_posted = False
    emitted = []

    def respond(request):
        nonlocal pin_posted
        method, path = request.method, request.url.path
        calls.append((method, path))
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.4.4"})
        if path == READ and method == "GET":
            row = metadata(tmp_path)
            row["model"] = PIN if pin_posted and result == "exact" else {
                "providerID": "opencode", "id": "deepseek-v4.1-flash-free",
            }
            return httpx.Response(200, json={"data": row})
        if path == "/api/model":
            assert request.url.params["location[directory]"] == str(tmp_path)
            rows = [{"providerID": "opencode", "modelID": "deepseek-v4.1-flash-free"}]
            if result != "free_only":
                rows.append({"providerID": provider_id, "modelID": model_id})
            return httpx.Response(200, json={"data": rows})
        if path == f"{READ}/model" and method == "POST":
            assert request.url.params["location[directory]"] == str(tmp_path)
            assert json.loads(request.content) == {"model": PIN}
            pin_posted = True
            return httpx.Response(404 if result == "unavailable" else 204)
        if path == "/api/event":
            return completed()
        if method == "GET" and path == f"{READ}/message":
            return persisted()
        if path == PROMPT and method == "POST":
            assert result == "exact", "No prompt can reach a fallback model"
            assert request.url.params["location[directory]"] == str(tmp_path)
            return receipt()
        pytest.fail(f"Unexpected OpenCode route: {method} {path}")

    async def emit(frame):
        emitted.append(frame["type"])

    async def main():
        adapter = make_adapter(tmp_path, respond)
        await adapter.send_prompt(
            session_id=SESSION, text="test exact model", request_id="test-model-pin",
            emit=emit, request_approval=AsyncMock(),
            options={"_orchWorktreeCwd": str(tmp_path), "model": f"{provider_id}/{model_id}"},
        )

    if result == "exact":
        asyncio.run(main())
        assert ("GET", READ) in calls[calls.index(("POST", f"{READ}/model")) + 1:calls.index(("POST", PROMPT))]
        assert emitted == ["Accepted", "Completed"]
    else:
        with pytest.raises((*REJECTION, httpx.HTTPStatusError)):
            asyncio.run(main())
        assert pin_posted is (result != "free_only")
        assert ("POST", PROMPT) not in calls and "Accepted" not in emitted
