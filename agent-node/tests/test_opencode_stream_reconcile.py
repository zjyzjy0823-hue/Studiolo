import asyncio
import json

import httpx
import pytest

from agent_node.adapters.opencode import OpenCodeAdapter


SESSION = "ses-test"
PROMPT_PATH = f"/api/session/{SESSION}/prompt"
HISTORY_PATH = f"/api/session/{SESSION}/history"
TURN_IDS = {"sessionId": SESSION, "runId": "run-1", "requestId": "req-1"}
ACCEPTED = {"type": "Accepted", "provider": "opencode", **TURN_IDS}


def _text_delta():
    return {"type": "session.text.delta", "data": {"sessionID": SESSION, "delta": "hello"}}


def _run_turn(tmp_path, stream_events, history=None):
    requests = []
    emitted = []

    def respond(request):
        requests.append((request.method, request.url.path, dict(request.url.params)))
        if (request.method, request.url.path) == ("GET", "/api/event"):
            return httpx.Response(
                200,
                text="".join(f"data: {json.dumps(event)}\n\n" for event in stream_events),
                headers={"content-type": "text/event-stream"},
            )
        if (request.method, request.url.path) == ("POST", PROMPT_PATH):
            return httpx.Response(204)
        if (request.method, request.url.path) == ("GET", HISTORY_PATH) and history is not None:
            if isinstance(history, Exception):
                raise history
            return history
        pytest.fail(f"Unexpected request: {request.method} {request.url}")

    async def emit(event):
        emitted.append(event)

    async def request_approval(*_):
        pytest.fail("Unexpected approval request")

    async def run():
        adapter = OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(respond))
        async with adapter._client() as client:
            await adapter._send_prompt_v2(
                client,
                session_id=SESSION,
                text="hi",
                run_id=TURN_IDS["runId"],
                request_id=TURN_IDS["requestId"],
                emit=emit,
                request_approval=request_approval,
            )

    asyncio.run(run())
    return emitted, requests


@pytest.mark.parametrize(
    "outer, inner",
    [
        pytest.param({"seq": 7}, {"seq": 8}, id="event-seq-preferred"),
        pytest.param(None, {"seq": 7}, id="data-seq-fallback"),
        pytest.param({"seq": True}, {"seq": 7}, id="invalid-event-seq"),
    ],
)
def test_closed_v2_stream_reconciles_success_after_watermark(tmp_path, outer, inner):
    delta = _text_delta()
    if outer is not None:
        delta["durable"] = outer
    delta["data"]["durable"] = inner
    other_session = {
        "type": "session.execution.succeeded",
        "durable": {"seq": 99},
        "data": {"sessionID": "ses-other"},
    }
    history = httpx.Response(200, json={"data": [{"type": "session.execution.succeeded"}], "hasMore": False})

    emitted, requests = _run_turn(tmp_path, [delta, other_session], history)

    assert requests == [
        ("GET", "/api/event", {}),
        ("POST", PROMPT_PATH, {}),
        ("GET", HISTORY_PATH, {"limit": "100", "after": "7"}),
    ]
    assert emitted == [
        ACCEPTED,
        {"type": "TextDelta", "sessionId": SESSION, "runId": "run-1", "text": "hello"},
        {"type": "Completed", **TURN_IDS},
    ]


def test_closed_v2_stream_reconciles_latest_terminal_failure(tmp_path):
    history = httpx.Response(200, json={"data": [
        {"type": "session.execution.succeeded"},
        {"type": "session.execution.failed", "data": {"error": {
            "name": "APIError", "data": {"message": "Model unavailable", "statusCode": 429},
        }}},
        {"type": "session.text.ended"},
    ], "hasMore": False})

    emitted, requests = _run_turn(tmp_path, [_text_delta()], history)

    assert requests[-1] == ("GET", HISTORY_PATH, {"limit": "100"})
    assert [event["type"] for event in emitted] == ["Accepted", "TextDelta", "Failed"]
    assert emitted[-1] == {
        "type": "Failed", "provider": "opencode", **TURN_IDS, "code": "429", "message": "Model unavailable",
    }


def test_closed_v2_stream_reconciles_interruption_from_list(tmp_path):
    history = httpx.Response(200, json=[{"type": "session.execution.interrupted"}])

    emitted, _ = _run_turn(tmp_path, [], history)

    assert emitted == [ACCEPTED, {
        "type": "Failed", "provider": "opencode", **TURN_IDS, "code": "cancelled",
        "message": "已中断当前 OpenCode 任务",
    }]


@pytest.mark.parametrize(
    "history",
    [
        pytest.param(httpx.Response(200, json={"data": [], "hasMore": False}), id="empty"),
        pytest.param(httpx.Response(200, json=[{"type": "session.text.ended"}]), id="non-terminal"),
        pytest.param(httpx.Response(404), id="404"),
        pytest.param(httpx.Response(503), id="503"),
        pytest.param(httpx.Response(200, text="<html>fallback</html>", headers={"content-type": "text/html"}), id="html"),
        pytest.param(httpx.ReadTimeout("history timed out"), id="transport-error"),
    ],
)
def test_closed_v2_stream_falls_back_without_durable_terminal(tmp_path, history):
    emitted, requests = _run_turn(tmp_path, [], history)

    assert requests[-1] == ("GET", HISTORY_PATH, {"limit": "100"})
    assert emitted == [ACCEPTED, {
        "type": "Failed", "provider": "opencode", **TURN_IDS, "code": "stream_closed",
        "message": "opencode v2 事件流已关闭但未收到完成信号",
    }]


def test_v2_stream_terminal_skips_durable_history(tmp_path):
    emitted, requests = _run_turn(tmp_path, [
        _text_delta(),
        {"type": "session.execution.succeeded", "data": {"sessionID": SESSION}},
    ])

    assert requests == [("GET", "/api/event", {}), ("POST", PROMPT_PATH, {})]
    assert [event["type"] for event in emitted] == ["Accepted", "TextDelta", "Completed"]
    assert emitted[-1] == {"type": "Completed", **TURN_IDS}
