import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import PathOutsideAllowedRootsError


SESSION = "ses-test"
MODEL = "deepseek-v4.1-flash"
PROVIDER = "opencode-go"
FULL_MODEL = f"{PROVIDER}/{MODEL}"
INVALID_EFFORT = f"模型 {FULL_MODEL} 不支持档位 ultra；可选：high, low, medium"


def _mock_opencode(tmp_path, respond, *, prefix="/api", directory=None):
    def handler(request):
        if request.method != "GET":
            return respond(request)
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"}) if prefix else httpx.Response(404)
        if path == f"{prefix}/session/{SESSION}":
            session = {"id": SESSION, "directory": str(directory or tmp_path)}
            return httpx.Response(200, json={"data": session} if prefix else session)
        if path == "/provider":
            return httpx.Response(200, json={"connected": [PROVIDER], "all": [{
                "id": PROVIDER, "models": {MODEL: {"name": "DeepSeek", "variants": {"low": {}, "medium": {}}}},
            }]})
        if path == "/api/model":
            return httpx.Response(200, json={"data": [
                {"providerID": PROVIDER, "id": MODEL, "variants": [{"id": "high"}, "low"]},
            ]})
        return respond(request)

    return OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("model_id", [FULL_MODEL, MODEL])
def test_opencode_v2_sets_session_model(tmp_path, model_id):
    posted = []

    def respond(request):
        assert request.method == "POST" and request.url.path == f"/api/session/{SESSION}/model"
        posted.append(json.loads(request.content))
        return httpx.Response(204)

    adapter = _mock_opencode(tmp_path, respond)
    assert asyncio.run(adapter.set_session_model(session_id=SESSION, model_id=model_id)) == {"currentModel": model_id}
    assert posted == [{"model": {"providerID": PROVIDER, "id": MODEL}}]


def test_opencode_v1_does_not_set_session_model(tmp_path):
    def respond(request):
        pytest.fail(f"Unexpected request: {request.method} {request.url.path}")

    adapter = _mock_opencode(tmp_path, respond, prefix="")
    assert asyncio.run(adapter.set_session_model(session_id=SESSION, model_id=FULL_MODEL)) is None


def test_opencode_v2_propagates_missing_session_when_setting_model(tmp_path):
    def respond(request):
        assert request.method == "POST" and request.url.path == f"/api/session/{SESSION}/model"
        return httpx.Response(404, json={"name": "SessionNotFoundError"})

    adapter = _mock_opencode(tmp_path, respond)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        asyncio.run(adapter.set_session_model(session_id=SESSION, model_id=FULL_MODEL))
    assert exc.value.response.status_code == 404
    assert exc.value.response.json()["name"] == "SessionNotFoundError"


def test_opencode_v2_checks_session_workspace_before_setting_model(tmp_path):
    def respond(request):
        pytest.fail(f"Unexpected request: {request.method} {request.url.path}")

    adapter = _mock_opencode(tmp_path, respond, directory=tmp_path.parent)
    with pytest.raises(PathOutsideAllowedRootsError, match="outside the allowed workspace"):
        asyncio.run(adapter.set_session_model(session_id=SESSION, model_id=FULL_MODEL))


def test_opencode_variant_validation_merges_model_catalogs(tmp_path):
    def respond(request):
        pytest.fail(f"Unexpected request: {request.method} {request.url.path}")

    adapter = _mock_opencode(tmp_path, respond)
    assert asyncio.run(adapter.list_models()) == [
        {"id": FULL_MODEL, "label": "DeepSeek", "provider": PROVIDER, "efforts": ["low", "medium", "high"]},
    ]
    for effort in ("low", "medium", "high", None):
        adapter._validate_model_variant(FULL_MODEL, effort)
    with pytest.raises(ValueError) as exc:
        adapter._validate_model_variant(FULL_MODEL, "ultra")
    assert str(exc.value) == INVALID_EFFORT
    adapter._validate_model_variant(f"other-provider/{MODEL}", "ultra")


@pytest.mark.parametrize("prefix", ["", "/api"], ids=["v1", "v2"])
@pytest.mark.parametrize("model_id", [FULL_MODEL, MODEL], ids=["full-id", "default-provider"])
def test_opencode_prompt_validates_variant_before_sending(tmp_path, prefix, model_id):
    session_path = f"{prefix}/session/{SESSION}"
    prompt_path = f"{session_path}/{'prompt' if prefix else 'prompt_async'}"
    posts = []

    def respond(request):
        path = request.url.path
        if request.method == "POST":
            posts.append((path, json.loads(request.content)))
            return httpx.Response(204)
        if path == f"{session_path}/message" and not prefix:
            return httpx.Response(200, json=[])
        assert request.method == "GET" and path == f"{prefix}/event"
        if prefix:
            events = [{"type": "session.execution.succeeded", "data": {"sessionID": SESSION}}]
        else:
            events = [
                {"type": "message.part.updated", "properties": {
                    "part": {"sessionID": SESSION, "type": "text"}, "delta": "done",
                }},
                {"type": "session.idle", "properties": {"sessionID": SESSION}},
            ]
        return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
                              headers={"content-type": "text/event-stream"})

    async def run():
        adapter = _mock_opencode(tmp_path, respond, prefix=prefix)
        await adapter.list_models()
        emit = AsyncMock()
        args = {"session_id": SESSION, "text": "hi", "emit": emit, "request_approval": AsyncMock()}
        with pytest.raises(ValueError) as exc:
            await adapter.send_prompt(**args, request_id="invalid", options={"model": model_id, "effort": "ultra"})
        assert str(exc.value) == INVALID_EFFORT
        assert posts == []

        await asyncio.wait_for(adapter.send_prompt(
            **args, request_id="valid", options={"model": model_id, "effort": "high"},
        ), timeout=1)
        if prefix:
            assert posts == [
                (f"{session_path}/model", {"model": {"providerID": PROVIDER, "id": MODEL, "variant": "high"}}),
                (prompt_path, {"prompt": {"text": "hi"}}),
            ]
        else:
            assert posts == [(prompt_path, {
                "parts": [{"type": "text", "text": "hi"}],
                "model": {"providerID": PROVIDER, "modelID": MODEL},
                "variant": "high",
            })]
        assert emit.await_args.args[0]["type"] == "Completed"

    asyncio.run(run())
