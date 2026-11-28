import asyncio

import httpx
import pytest

from agent_node.adapters.opencode import OpenCodeAdapter


SESSION = "ses-test"


def _mock_opencode(tmp_path, prefix, respond):
    paths = []

    def handler(request):
        assert request.method == "GET"
        path = request.url.path
        paths.append(path)
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"}) if prefix else httpx.Response(404)
        if path == f"{prefix}/session/{SESSION}":
            session = {"id": SESSION}
            if prefix:
                return httpx.Response(200, json={"data": {**session, "location": {"directory": str(tmp_path)}}})
            return httpx.Response(200, json={**session, "directory": str(tmp_path)})
        return respond(request)

    adapter = OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(handler))
    return adapter, paths


def test_opencode_v1_todo_normalizes_items(tmp_path):
    def respond(request):
        assert request.url.path == f"/session/{SESSION}/todo"
        assert dict(request.url.params) == {"directory": str(tmp_path)}
        return httpx.Response(200, json=[
            {"id": "a", "content": " First ", "title": "ignored", "status": "in_progress", "priority": "high"},
            {"title": "Second", "status": "in-progress", "priority": "medium"},
            {"text": "Third", "status": "running", "priority": "low"},
            {"id": 0, "content": "Fourth", "status": "done"},
            {"content": "Fifth", "status": "completed"},
            {"content": "Sixth", "status": "cancelled"},
            {"content": "Seventh", "status": "canceled"},
            {"content": "Eighth", "status": "skipped"},
            {"content": " ", "text": "Ninth", "status": "unknown"},
            {"content": " "}, None, {"content": {"invalid": True}},
            {"content": "Tenth", "status": [], "priority": {}},
        ])

    adapter, paths = _mock_opencode(tmp_path, "", respond)
    assert asyncio.run(adapter.get_todo(session_id=SESSION)) == [
        {"id": "a", "content": "First", "status": "in_progress", "priority": "high"},
        {"id": "1", "content": "Second", "status": "in_progress", "priority": "medium"},
        {"id": "2", "content": "Third", "status": "in_progress", "priority": "low"},
        {"id": "0", "content": "Fourth", "status": "completed"},
        {"id": "4", "content": "Fifth", "status": "completed"},
        {"id": "5", "content": "Sixth", "status": "cancelled"},
        {"id": "6", "content": "Seventh", "status": "cancelled"},
        {"id": "7", "content": "Eighth", "status": "cancelled"},
        {"id": "8", "content": "Ninth", "status": "pending"},
        {"id": "12", "content": "Tenth", "status": "pending"},
    ]
    assert paths == ["/api/info", f"/session/{SESSION}", f"/session/{SESSION}/todo"]


@pytest.mark.parametrize("status, expected", [(404, None), (200, [])])
def test_opencode_v1_todo_missing_or_empty(tmp_path, status, expected):
    def respond(request):
        assert request.url.path == f"/session/{SESSION}/todo"
        return httpx.Response(status, json=[])

    adapter, _ = _mock_opencode(tmp_path, "", respond)
    assert asyncio.run(adapter.get_todo(session_id=SESSION)) == expected


@pytest.mark.parametrize("v2_status", [200, 404, 405, 501])
def test_opencode_v2_todo_prefers_api_and_falls_back(tmp_path, v2_status):
    row = {"title": "Check build", "status": "done"}

    def respond(request):
        if request.url.path == f"/api/session/{SESSION}/todo":
            assert not request.url.params
            return httpx.Response(v2_status, json={"data": [row]})
        assert request.url.path == f"/session/{SESSION}/todo"
        assert dict(request.url.params) == {"directory": str(tmp_path)}
        return httpx.Response(200, json=[row])

    adapter, paths = _mock_opencode(tmp_path, "/api", respond)
    assert asyncio.run(adapter.get_todo(session_id=SESSION)) == [
        {"id": "0", "content": "Check build", "status": "completed"},
    ]
    assert paths == ["/api/info", f"/api/session/{SESSION}", f"/api/session/{SESSION}/todo"] + (
        [f"/session/{SESSION}/todo"] if v2_status != 200 else []
    )


def test_opencode_v2_todo_falls_back_when_api_returns_html(tmp_path):
    def respond(request):
        if request.url.path == f"/api/session/{SESSION}/todo":
            return httpx.Response(200, text="<html>SPA fallback</html>", headers={"Content-Type": "text/html"})
        assert request.url.path == f"/session/{SESSION}/todo"
        assert dict(request.url.params) == {"directory": str(tmp_path)}
        return httpx.Response(200, json=[{"id": "legacy", "content": "Check build", "status": "done"}])

    adapter, paths = _mock_opencode(tmp_path, "/api", respond)
    assert asyncio.run(adapter.get_todo(session_id=SESSION)) == [
        {"id": "legacy", "content": "Check build", "status": "completed"},
    ]
    assert paths[-2:] == [f"/api/session/{SESSION}/todo", f"/session/{SESSION}/todo"]


@pytest.mark.parametrize("wrapped", [True, False])
def test_opencode_v2_context_prefers_latest_usable_assistant(tmp_path, wrapped):
    items = [
        {"type": "assistant", "tokens": {"input": 1}},
        {"role": "assistant", "tokens": {"input": 20, "output": 4, "reasoning": 3, "cache": {"read": 5, "write": 2}},
         "model": {"providerID": "test", "id": "model"}},
        {"type": "assistant", "tokens": {"input": 100}, "error": {"message": "failed"}},
        {"type": "assistant", "tokens": {"input": 100}, "summary": True},
        {"type": "assistant"},
        {"type": "user", "tokens": {"input": 100}},
        None,
    ]

    def respond(request):
        assert request.url.path == f"/api/session/{SESSION}/context"
        assert request.extensions["timeout"]["read"] == 4
        return httpx.Response(200, json={"data": items} if wrapped else items)

    adapter, paths = _mock_opencode(tmp_path, "/api", respond)
    adapter._model_context_windows["test/model"] = 1000
    assert asyncio.run(adapter.get_context_usage(session_id=SESSION)) == {
        "usedTokens": 34, "source": "last-request", "capacityTokens": 1000, "model": "test/model",
    }
    assert paths == ["/api/info", f"/api/session/{SESSION}", f"/api/session/{SESSION}/context"]


@pytest.mark.parametrize("context", ["missing", "html", "empty", "server_error", "timeout"])
def test_opencode_v2_context_falls_back_to_history(tmp_path, context):
    def respond(request):
        if request.url.path == f"/api/session/{SESSION}/context":
            if context == "timeout":
                raise httpx.ReadTimeout("context timed out", request=request)
            if context == "missing":
                return httpx.Response(404)
            if context == "html":
                return httpx.Response(200, text="<html>SPA fallback</html>", headers={"Content-Type": "text/html"})
            if context == "server_error":
                return httpx.Response(503)
            return httpx.Response(200, json={"data": []})
        assert request.url.path == f"/api/session/{SESSION}/message"
        return httpx.Response(200, json={"data": [{"type": "assistant", "tokens": {"input": 11, "output": 2}}]})

    adapter, paths = _mock_opencode(tmp_path, "/api", respond)
    assert asyncio.run(adapter.get_context_usage(session_id=SESSION)) == {"usedTokens": 13, "source": "last-request"}
    assert paths[-1] == f"/api/session/{SESSION}/message"
