import asyncio
import json
import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.opencode import OpenCodeAdapter, UnsupportedProtocol, _opencode_compaction


HTML = "<html>SPA fallback</html>"
SESSION = "ses-test"


def _adapter(tmp_path, respond):
    return OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(respond))


def _sse(events):
    return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
                          headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize("event_type", [
    "session.next.compaction.ended", "session.next.compaction.ended.1",
    "session.compaction.ended", "session.compacted",
])
def test_v2_compaction_event_names_and_reconnect_history_dedup(tmp_path, event_type):
    session_path = f"/api/session/{SESSION}"
    history_ids = ["msg_old"]
    history_limits = []
    subscriptions = 0

    def ended(message_id):
        data = {"sessionID": SESSION, "messageID": message_id, "text": message_id, "timestamp": 1000}
        if event_type == "session.next.compaction.ended.1":
            return {"type": "sync", "syncEvent": {"type": event_type, "data": data}}
        if event_type == "session.compacted":
            return {"type": event_type, "data": {"sessionID": SESSION}}
        return {"type": event_type, "data": data}

    def respond(request):
        nonlocal subscriptions
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"})
        if path == session_path:
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        if path == f"{session_path}/message":
            history_limits.append(int(request.url.params["limit"]))
            return httpx.Response(200, json=[
                {"id": item, "type": "compaction", "summary": item, "time": {"created": time}}
                for time, item in enumerate(history_ids, 1)
            ])
        if path == "/api/event":
            subscriptions += 1
            frames = [ended("msg_old"), ended("msg_new")] if event_type != "session.compacted" else [ended("msg_new")]
            return _sse([*frames, {"type": "session.execution.succeeded", "data": {"sessionID": SESSION}}])
        if path == f"{session_path}/prompt":
            if "msg_new" not in history_ids:
                history_ids.append("msg_new")
            return httpx.Response(204)
        raise AssertionError(path)

    async def run():
        adapter = _adapter(tmp_path, respond)
        assert [row["id"] for row in await adapter.get_history(session_id=SESSION)] == ["sys-cmp-msg_old"]
        emit = AsyncMock()
        for request_id in ("run-1", "run-2"):
            await adapter.send_prompt(session_id=SESSION, text="Continue", request_id=request_id,
                                      emit=emit, request_approval=AsyncMock())
        [compacted] = [call.args[0] for call in emit.await_args_list if call.args[0]["type"] == "SessionCompacted"]
        assert compacted["runId"] == "run-1" and compacted["messageId"] == "sys-cmp-msg_new"
        assert compacted["systemEvent"]["detail"]["summary"] == "msg_new"
        assert subscriptions == 2
        assert history_limits[1:] == ([8, 8] if event_type == "session.compacted" else [])
        assert (await adapter.get_history(session_id=SESSION))[-1]["id"] == compacted["messageId"]

    asyncio.run(run())


def test_v1_compaction_with_empty_summary_keeps_boundary():
    row = {"info": {"id": "msg-summary", "role": "assistant", "summary": True}, "parts": []}
    boundary = _opencode_compaction(row, event_id="evt-fallback")
    assert boundary["id"] == "sys-cmp-msg-summary"
    assert boundary["systemEvents"][0]["detail"].get("summary", "") == ""
    del row["info"]["id"]
    assert _opencode_compaction(row, event_id="evt-fallback")["id"] == "sys-cmp-evt-fallback"


@pytest.mark.parametrize("info_status, generation, prefix", [(200, "2.x", "/api"), (404, "1.x", "")])
def test_generation_and_prefix(tmp_path, info_status, generation, prefix):
    def respond(request):
        assert request.url.path == "/api/info"
        assert request.extensions["timeout"]["read"] == 2.0
        if generation == "2.x":
            return httpx.Response(200, json={"version": "2.0.0"})
        if info_status == 404:
            return httpx.Response(404)
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    async def run():
        adapter = _adapter(tmp_path, respond)
        async with adapter._client() as client:
            assert await adapter._detect_generation(client) == generation
            assert await adapter._detect_api_prefix(client) == prefix
        probe = await adapter.probe()
        assert probe.version == (f"opencode-{generation}" if generation else "")
        assert probe.status == ("ready" if generation else "unavailable")

    asyncio.run(run())


def test_opencode_1196_html_info_and_global_health(tmp_path):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/info":
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "1.19.6"})
        return httpx.Response(503)

    async def run():
        adapter = _adapter(tmp_path, respond)
        probe = await adapter.probe()
        assert probe.version == "opencode-1.x"
        assert probe.status == "ready"
        assert paths == ["/api/info", "/global/health"]

    asyncio.run(run())


def test_html_info_and_failed_health_is_unavailable(tmp_path):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/info":
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
        return httpx.Response(503)

    async def run():
        adapter = _adapter(tmp_path, respond)
        async with adapter._client() as client:
            assert await adapter._detect_generation(client) is None
        probe = await adapter.probe()
        assert probe.version == ""
        assert probe.status == "unavailable"
        assert paths == ["/api/info", "/global/health", "/api/health", "/api/info", "/global/health", "/api/health"]

    asyncio.run(run())


@pytest.mark.parametrize("health_path", ["/global/health", "/api/health", None])
def test_health_fallback_after_info_timeout(tmp_path, health_path):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/info":
            raise httpx.ReadTimeout("offline probe", request=request)
        if request.url.path == health_path:
            return httpx.Response(200, json={"healthy": True})
        return httpx.Response(503)

    async def run():
        adapter = _adapter(tmp_path, respond)
        probe = await adapter.probe()
        assert probe.version == ("opencode-1.x" if health_path else "")
        assert paths == ["/api/info", "/global/health"] + ([] if health_path == "/global/health" else ["/api/health"])

    asyncio.run(run())


@pytest.mark.parametrize("generation, approve, expected_reply, upstream_status", [
    ("1.x", "allow_once", "once", 200), ("1.x", "deny", "reject", 404),
    ("2.x", "allow_session", "always", 204), ("2.x", "deny", "reject", 404),
])
def test_permission_events_reply_once(tmp_path, caplog, generation, approve, expected_reply, upstream_status):
    v2 = generation == "2.x"
    event_field = "data" if v2 else "properties"
    details = {"action": "read", "resources": ["README.md", "LICENSE"]} if v2 else {
        "permission": "edit", "patterns": ["src/main.py", "tests/test_main.py"],
    }
    permission = {"type": "permission.asked", event_field: {"id": "per-1", "sessionID": SESSION, "title": "Old title", **details}}
    terminal = {"type": "session.execution.succeeded", "data": {"sessionID": SESSION}} if v2 else {
        "type": "session.idle", "properties": {"sessionID": SESSION},
    }
    events = [permission, permission]
    if not v2:
        events.append({"type": "message.part.updated", "properties": {
            "part": {"sessionID": SESSION, "type": "text"}, "delta": "done",
        }})
    events.append(terminal)
    session_path = f"/api/session/{SESSION}" if v2 else f"/session/{SESSION}"
    permission_path = f"{session_path}/permission/per-1/reply" if v2 else "/permission/per-1/reply"
    replies = []

    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"}) if v2 else httpx.Response(404)
        if path == session_path:
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        if path == f"{session_path}/message":
            return httpx.Response(200, json=[])
        if path == ("/api/event" if v2 else "/event"):
            return _sse(events)
        if path == f"{session_path}/{'prompt' if v2 else 'prompt_async'}":
            return httpx.Response(204)
        assert request.method == "POST" and path == permission_path
        replies.append(json.loads(request.content))
        if upstream_status == 204:
            return httpx.Response(204)
        return httpx.Response(upstream_status, json=True if upstream_status == 200 else {"name": "PermissionNotFoundError"})

    async def run():
        callback = AsyncMock(return_value=approve)
        emit = AsyncMock()
        await asyncio.wait_for(_adapter(tmp_path, respond).send_prompt(
            session_id=SESSION, text="do it", request_id="r1", emit=emit, request_approval=callback,
        ), timeout=1)
        expected_description = "read: README.md, LICENSE" if v2 else "edit: src/main.py, tests/test_main.py"
        callback.assert_awaited_once_with(SESSION, "per-1", expected_description, "medium")
        assert replies == [{"reply": expected_reply}]
        assert emit.await_args.args[0]["type"] == "Completed"

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert ("no longer exists" in caplog.text) == (upstream_status == 404)


def test_v1_question_event_and_reply_reject(tmp_path):
    requests = []
    form_id = "que-1"
    events = [
        {"type": "question.asked", "properties": {"id": form_id, "sessionID": SESSION, "questions": [
            {"header": "Environment", "question": "Which environment?", "options": [{"label": "Staging", "description": "Test data"}]},
            {"header": "Options", "question": "Which options?", "options": [{"label": "A"}, {"label": "B"}], "multiple": True, "custom": False},
        ]}},
        {"type": "question.replied", "properties": {"requestID": form_id, "sessionID": SESSION}},
        {"type": "message.part.updated", "properties": {"part": {"sessionID": SESSION, "type": "text"}, "delta": "done"}},
        {"type": "session.idle", "properties": {"sessionID": SESSION}},
    ]

    def respond(request):
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(404)
        if path == f"/session/{SESSION}":
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        if path == f"/session/{SESSION}/message":
            return httpx.Response(200, json=[])
        if path == "/event":
            return _sse(events)
        if path == f"/session/{SESSION}/prompt_async":
            return httpx.Response(204)
        assert request.method == "POST"
        assert request.url.params["directory"] == str(tmp_path)
        requests.append((path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json=True)

    async def run():
        adapter = _adapter(tmp_path, respond)
        emitted = []

        async def emit(event):
            emitted.append(event)
            if event["type"] == "FormRequest":
                assert event["formId"] == form_id and event["title"] == "Environment"
                assert event["fields"][0]["options"] == [{"label": "Staging", "description": "Test data", "value": "Staging"}]
                assert event["fields"][1]["type"] == "multiselect"
                answer = {event["fields"][1]["key"]: ["B", "A"], event["fields"][0]["key"]: "Staging"}
                result = await adapter.reply_form(session_id=event["sessionId"], form_id=event["formId"], answer=answer)
                assert result == {"sessionId": SESSION, "formId": form_id, "cancelled": False}

        await asyncio.wait_for(adapter.send_prompt(session_id=SESSION, text="choose", request_id="r1", emit=emit,
                                                   request_approval=AsyncMock()), timeout=1)
        assert [event["type"] for event in emitted] == ["Accepted", "FormRequest", "FormResolved", "TextDelta", "Completed"]
        assert (await adapter.reply_form(session_id=SESSION, form_id="que-2", cancel=True))["cancelled"] is True
        assert requests == [(f"/question/{form_id}/reply", {"answers": [["Staging"], ["B", "A"]]}), ("/question/que-2/reject", None)]

    asyncio.run(run())


def test_v2_form_uses_global_scope_from_event(tmp_path):
    events = [
        {"type": "form.created", "data": {"form": {"id": "frm-1", "sessionID": "global", "fields": []}}},
        {"type": "form.replied", "data": {"id": "frm-1", "sessionID": "global"}},
        {"type": "session.execution.succeeded", "data": {"sessionID": SESSION}},
    ]
    calls = []

    def respond(request):
        if request.url.path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"})
        if request.url.path == f"/api/session/{SESSION}":
            return httpx.Response(200, json={"data": {"id": SESSION, "location": {"directory": str(tmp_path)}}})
        if request.url.path == "/api/event":
            return _sse(events)
        if request.url.path == f"/api/session/{SESSION}/prompt":
            return httpx.Response(204)
        assert request.method == "POST"
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(204)

    async def run():
        adapter = _adapter(tmp_path, respond)
        emitted = []

        async def emit(event):
            emitted.append(event)
            if event["type"] == "FormRequest":
                await adapter.reply_form(session_id=event["sessionId"], form_id=event["formId"], answer={"env": "prod"})

        await adapter.send_prompt(session_id=SESSION, text="choose", request_id="r1", emit=emit, request_approval=AsyncMock())
        assert [event["type"] for event in emitted] == ["Accepted", "FormRequest", "FormResolved", "Completed"]
        await adapter.reply_form(session_id=SESSION, form_id="frm-2", answer={"env": "test"})
        assert calls == [("/api/session/global/form/frm-1/reply", {"answer": {"env": "prod"}}),
                         (f"/api/session/{SESSION}/form/frm-2/reply", {"answer": {"env": "test"}})]

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["delete", "reject", None])
def test_v2_form_cancel_uses_documented_operation(tmp_path, operation):
    paths = {}
    template = "/api/session/{sessionID}/form/{formID}"
    if operation == "delete":
        paths[template] = {"delete": {}}
    elif operation == "reject":
        paths[f"{template}/reject"] = {"post": {}}
    mutations = []

    def respond(request):
        if request.url.path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"})
        if request.url.path == "/doc":
            return httpx.Response(200, json={"paths": paths})
        if request.url.path == f"/api/session/{SESSION}":
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        mutations.append((request.method, request.url.path))
        return httpx.Response(204)

    result = asyncio.run(_adapter(tmp_path, respond).reply_form(session_id=SESSION, form_id="frm-1", cancel=True))
    url = f"/api/session/{SESSION}/form/frm-1"
    if operation is None:
        assert result == {"supported": False}
        assert mutations == []
    else:
        assert result["cancelled"] is True
        assert mutations == [("DELETE", url) if operation == "delete" else ("POST", f"{url}/reject")]


@pytest.mark.parametrize("unsupported", ["html-info", "missing-question"])
def test_unsupported_form_reply(tmp_path, unsupported):
    def respond(request):
        if request.url.path == "/api/info" and unsupported == "html-info":
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
        if unsupported == "html-info" and request.url.path in ("/global/health", "/api/health"):
            return httpx.Response(503)
        if request.url.path == f"/session/{SESSION}":
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        assert unsupported == "missing-question" and request.url.path in ("/api/info", "/question/que-1/reply")
        return httpx.Response(404)

    result = asyncio.run(_adapter(tmp_path, respond).reply_form(session_id=SESSION, form_id="que-1"))
    assert result == {"supported": False}


def test_html_responses_are_not_successful_writes_or_quota(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    writes = []

    def respond(request):
        if request.url.path == "/api/info":
            return httpx.Response(404)
        if request.method == "GET" and request.url.path == f"/session/{SESSION}":
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        writes.append((request.method, request.url.path))
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    async def run():
        adapter = _adapter(tmp_path, respond)
        with pytest.raises(UnsupportedProtocol, match="PATCH"):
            await adapter.rename_session(session_id=SESSION, title="New title")
        with pytest.raises(UnsupportedProtocol, match="DELETE"):
            await adapter.delete_session(session_id=SESSION)
        with pytest.raises(UnsupportedProtocol, match="POST"):
            await adapter.reply_form(session_id=SESSION, form_id="que-1")
        assert (await adapter.read_subscription_quota())["status"] == "unsupported"
        assert writes == [("PATCH", f"/session/{SESSION}"), ("DELETE", f"/session/{SESSION}"),
                          ("POST", "/question/que-1/reply"), ("GET", "/api/experimental/usage/limits")]

    asyncio.run(run())


@pytest.mark.parametrize("details_status, delete_status", [(404, None), (200, 404), (200, 204)])
def test_delete_accepts_absence_or_no_content(tmp_path, details_status, delete_status):
    methods = []

    def respond(request):
        if request.url.path == "/api/info":
            return httpx.Response(404)
        assert request.url.path == f"/session/{SESSION}"
        methods.append(request.method)
        if request.method == "GET" and details_status == 200:
            return httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)})
        return httpx.Response(details_status if request.method == "GET" else delete_status)

    assert asyncio.run(_adapter(tmp_path, respond).delete_session(session_id=SESSION)) is None
    assert methods == (["GET"] if delete_status is None else ["GET", "DELETE"])
