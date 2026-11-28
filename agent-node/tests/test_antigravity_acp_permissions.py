import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from agent_node.adapters.mock import MockAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon
from test_antigravity_acp_core import fake_agy, records, submit


ALLOW_ONCE = {"kind": "allow_once", "optionId": "yes", "name": "Allow"}
ALLOW_ALWAYS = {"kind": "allow_always", "optionId": "always", "name": "Always allow",
                "_meta": {"agy.security.warning": "Applies to future requests"}}
REJECT_ONCE = {"kind": "reject_once", "optionId": "no", "name": "Deny"}


@pytest.mark.parametrize(("decision", "options", "chosen"), [
    ("allow_once", [ALLOW_ALWAYS, ALLOW_ONCE, REJECT_ONCE], "yes"),
    ("allow_session", [ALLOW_ONCE, ALLOW_ALWAYS, REJECT_ONCE], "always"),
    ("allow_session", [ALLOW_ONCE, REJECT_ONCE], "yes"),
    ("deny", [ALLOW_ONCE, REJECT_ONCE], "no"),
    ("deny", [ALLOW_ONCE], None),
    (TimeoutError(), [ALLOW_ONCE, REJECT_ONCE], "no"),
])
def test_tool_approval_reply(fake_agy, tmp_path, decision, options, chosen):
    setup, log = fake_agy
    approve = AsyncMock(side_effect=decision) if isinstance(decision, Exception) else AsyncMock(return_value=decision)

    async def run():
        async with setup(FAKE_AGY_PERMISSION_OPTIONS=json.dumps(options)) as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            assert (await submit(adapter, sid, approve=approve))[-1]["type"] == "Completed"
            command = "ls\nApplies to future requests" if ALLOW_ALWAYS in options else "ls"
            approve.assert_awaited_once_with(sid, "call-execute", command, "high")

    asyncio.run(run())
    expected = {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
    assert records(log)[-1]["result"] == {"outcome": expected}


@pytest.fixture
def make_node(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIOLO_SESSION_EVENTS", raising=False)
    monkeypatch.setattr("agent_node.daemon.Path.home", lambda: tmp_path)

    def make(adapter):
        config = NodeConfig("http://127.0.0.1:48197", "local-test", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        return AgentNodeDaemon(config, adapters={"antigravity": adapter, "mock": MockAdapter((tmp_path,))},
                               staging_dir=tmp_path)

    return make


async def command(node, method, sid, provider="antigravity", **fields):
    ws = AsyncMock()
    await node.handle_command(ws, {"type": method, "provider": provider, "sessionId": sid, **fields})
    ws.send.assert_awaited_once()
    return json.loads(ws.send.await_args.args[0])


@pytest.mark.parametrize("cancel", [False, True])
def test_interaction_waits_for_form_reply_with_auto_approve(fake_agy, tmp_path, make_node, cancel):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            node = make_node(adapter)
            form_ready = asyncio.Event()
            events = []

            async def collect(raw):
                events.append(json.loads(raw))
                if events[-1]["type"] == "FormRequest":
                    form_ready.set()

            ws = AsyncMock()
            ws.send.side_effect = collect
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                prompt = tasks.create_task(node.handle_command(ws, {
                    "type": "prompt.send", "provider": "antigravity", "sessionId": sid, "requestId": "ask",
                    "text": "interaction", "options": {"autoApprove": True},
                }))
                await form_ready.wait()
                assert not prompt.done()
                assert not any("result" in row for row in records(log))
                replay = await command(node, "session.subscribe", sid)
                form, = replay["pendingForms"]
                assert form["formId"] == "interaction_choice"
                assert form["title"] == "Choose an option"
                assert form["runId"] == form["requestId"] == "ask"
                assert form["fields"] == [{"key": "choice", "type": "string", "options": [
                    {"value": "yes", "label": "Allow"}, {"value": "no", "label": "Deny"},
                ]}]
                reply = await command(node, "form.reply", sid, formId=form["formId"], answer={"choice": "yes"},
                                      cancelled=cancel)
                assert reply["type"] == "FormResolved" and reply["cancelled"] == cancel
            assert events[-1]["type"] == "Completed"
            assert not any(event["type"] == "PermissionRequest" for event in events)
            assert (await command(node, "session.subscribe", sid))["pendingForms"] == []

    asyncio.run(run())
    expected = {"outcome": "cancelled"} if cancel else {"outcome": "selected", "optionId": "yes"}
    assert records(log)[-1]["result"] == {"outcome": expected}


def test_cancel_turn_closes_pending_form(fake_agy, tmp_path):
    setup, _ = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]

            async def cancel_turn(event):
                if event["type"] == "FormRequest":
                    await adapter.cancel(session_id=sid, run_id=event["runId"])

            events = await submit(adapter, sid, "interaction", emit=cancel_turn)
            assert events[-2]["type"] == "FormResolved" and events[-2]["cancelled"] is True
            assert events[-2]["formId"] == "interaction_choice"
            assert (events[-1]["type"], events[-1]["code"]) == ("Failed", "cancelled")
            with pytest.raises(ValueError, match="表单已关闭"):
                await adapter.reply_form(session_id=sid, form_id="interaction_choice", answer={"choice": "yes"})

    asyncio.run(run())


@pytest.mark.parametrize(("method", "target", "expected"), [
    ("fs/read_text_file", "note.txt", {"content": "second\n"}),
    ("fs/read_text_file", "../outside.txt", -32000),
    ("fs/read_text_file", "link.txt", -32000),
    ("fs/write_text_file", "note.txt", -32601),
    ("elicitation/create", "", {"action": "decline"}),
    ("unknown/method", "", -32601),
])
def test_client_requests_always_reply(fake_agy, tmp_path, method, target, expected):
    setup, log = fake_agy
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("first\nsecond\nthird\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (workspace / "link.txt").symlink_to(outside)
    request = {"method": method, "params": {"path": target, "line": 2, "limit": 1, "content": "overwrite"}}

    async def run():
        async with setup(FAKE_AGY_CLIENT_REQUEST=json.dumps(request)) as adapter:
            adapter.allowed_roots = (workspace,)
            sid = (await adapter.open_session(cwd=str(workspace)))["sessionId"]
            assert (await submit(adapter, sid))[-1]["type"] == "Completed"

    asyncio.run(run())
    response, = [row for row in records(log) if row.get("id") == "client-request"]
    if isinstance(expected, int):
        assert response["error"]["code"] == expected
    else:
        assert response["result"] == expected
    assert note.read_text() == "first\nsecond\nthird\n"


@pytest.mark.parametrize("patch", ["", "@@ -1 +1 @@\n-old\n+new"])
def test_todo_and_tool_diff(fake_agy, tmp_path, patch):
    setup, _ = fake_agy
    approve = AsyncMock(return_value="allow_once")

    async def run():
        async with setup(FAKE_AGY_UPDATE_STEPS="1", FAKE_AGY_DIFF_PATCH=patch, FAKE_AGY_APPROVAL_KIND="read") as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            events = await submit(adapter, sid, approve=approve)
            todo, = [event for event in events if event["type"] == "TodoUpdated"]
            assert todo["sessionId"] == sid and todo["runId"] == todo["requestId"] == "r1"
            assert todo["items"] == [
                {"id": "todo-1", "content": "Inspect", "priority": "medium", "status": "completed"},
                {"id": "todo-2", "content": "Test", "priority": "medium", "status": "in_progress"},
                {"id": "todo-3", "content": "Review", "priority": "medium", "status": "pending"},
            ]
            assert not any(event.get("callId") == "call-steps" for event in events)
            edit, = [event for event in events if event.get("callId") == "call-edit"
                     and event.get("status") == "completed"]
            assert edit["detail"] == (patch or "new text")
            assert edit["output"] == (f"edited note\n\n{patch}" if patch else "new text")
            approve.assert_awaited_once_with(sid, "call-execute", "List files", "medium")

    asyncio.run(run())


def test_daemon_reports_antigravity_effort_and_model(fake_agy, tmp_path, make_node, monkeypatch):
    setup, _ = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            node = make_node(adapter)
            updated = await command(node, "session.effort.set", sid, effort=" XHIGH ", requestId="effort")
            assert updated == {"type": "ContextUsage", "provider": "antigravity", "sessionId": sid,
                               "requestId": "effort", "currentEffort": "xhigh"}
            for method, kind in (("session.subscribe", "SessionStreamReplay"), ("session.history", "SessionHistory")):
                result = await command(node, method, sid)
                assert result["type"] == kind
                assert (result["currentModel"], result["currentEffort"]) == ("gemini-4-neon", "xhigh")
            unsupported = await command(node, "session.effort.set", sid, "mock", effort="high")
            assert unsupported["type"] == "Failed"
            assert unsupported["message"] == "当前适配器不支持直接切换思考强度"
            node._adapter_capabilities["antigravity"] = ("chat",)
            setter = AsyncMock()
            monkeypatch.setattr(adapter, "set_session_effort", setter)
            unsupported = await command(node, "session.effort.set", sid, effort="high")
            assert unsupported["message"] == "当前适配器不支持直接切换思考强度"
            setter.assert_not_awaited()

    asyncio.run(run())


def test_daemon_error_messages_keep_codes(fake_agy, tmp_path, make_node):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            node = make_node(adapter)
            large = await command(node, "prompt.send", sid, text="测" * (128 * 1024 // 3 + 1))
            assert (large["type"], large["code"], large["message"]) == (
                "Failed", "node_execution_error", "agy_prompt_too_large",
            )
        async with setup(FAKE_AGY_AGENT_VERSION="1.4.9") as adapter:
            failure = await command(make_node(adapter), "session.open", "", cwd=str(tmp_path))
            assert failure["type"] == "Failed"
            assert failure["message"].startswith("agy_version_unsupported: ")

    asyncio.run(run())
    assert all(row.get("method") != "session/prompt" for row in records(log))
