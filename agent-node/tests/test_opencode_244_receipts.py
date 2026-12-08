"""Contract from actual OpenCode 2.4.4: receipt-bound SSE and bounded GET-only recovery."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

import agent_node.adapters.opencode as open_code

SESSION = "ses_fixture"
OURS = "msg_accepted"
OTHER = "msg_sibling"
ASSISTANT = "msg_answer"
ROOT = f"/api/session/{SESSION}"
PROMPT = ROOT + "/prompt"
MESSAGES = ROOT + "/message"


def event(kind, **data):
    return {"type": kind, "data": {"sessionID": SESSION, **data}}


def wire(events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


def ack(*, ident=OURS, session_id=SESSION, kind="user"):
    return httpx.Response(200, json={"data": {"id": ident, "sessionID": session_id, "type": kind}})


def text_delta(value):
    return event("session.text.delta", assistantMessageID=ASSISTANT, delta=value)


def delivered(ident=OURS):
    return event("session.inbox.delivered", inboxID=ident)


def projected(text="hello world", *, ident=OURS, outcome="succeeded"):
    # Newest first according to this endpoint's requested order=desc.
    return [{"id": "msg_idle", "type": "idle", "outcome": outcome},
            {"id": ASSISTANT, "type": "assistant", "time": {"completed": 1000},
             "content": [{"type": "text", "text": text}]},
            {"id": ident, "type": "user", "text": "same user text on both turns"}]


class BrokenSSE(httpx.AsyncByteStream):
    def __init__(self, events):
        self.events = events

    async def __aiter__(self):
        yield wire(self.events)
        raise httpx.ReadError("simulated post-admission SSE disconnect")


def exercise(tmp_path, *, version="2.4.4", frames=(), recover=(), response=None, broken=False):
    calls = []
    emitted = []
    reads = iter(recover)
    def respond(req):
        method, path = req.method, req.url.path
        calls.append((method, path))
        if (method, path) == ("GET", "/api/info"):
            return httpx.Response(200, json={"version": version})
        if (method, path) == ("GET", ROOT):
            return httpx.Response(200, json={"data": {"id": SESSION, "location": {"directory": str(tmp_path)}}})
        if (method, path) == ("GET", "/api/event"):
            body = {"stream": BrokenSSE(frames)} if broken else {"content": wire(frames)}
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, **body)
        if (method, path) == ("POST", PROMPT):
            assert not emitted
            prompt = {"text": "fixture prompt"}
            assert json.loads(req.content) == (prompt if version == "2.4.4" else {"prompt": prompt})
            return response if response is not None else ack()
        if (method, path) == ("GET", MESSAGES):
            assert req.url.params == httpx.QueryParams(order="desc", limit="100")
            rows = next(reads, None)
            return httpx.Response(200, json={"data": rows}) if rows is not None else httpx.Response(503)
        pytest.fail(f"Unexpected {method} {path}")

    async def emit(value):
        emitted.append(value)

    async def run():
        adapter = open_code.OpenCodeAdapter((tmp_path,), serve_url="http://127.0.0.1:50240",
                                            transport=httpx.MockTransport(respond))
        error = None
        try:
            await asyncio.wait_for(adapter.send_prompt(session_id=SESSION, request_id="abc",
                                   text="fixture prompt", emit=emit, request_approval=AsyncMock()), 3)
        except (httpx.HTTPError, open_code.UnsupportedProtocol) as caught:
            error = caught
        return emitted, calls, error

    return asyncio.run(run())


def test_244_sends_flat_payload_once_and_waits_for_this_exact_receipt(tmp_path):
    prior = event("session.execution.succeeded")
    stray = {"type": "session.execution.succeeded", "data": {"sessionID": "ses_other"}}
    response, path, error = exercise(tmp_path, frames=[
        delivered(OTHER), text_delta("do not attribute older text"), prior,
        delivered(), stray, text_delta("hello"), event("session.execution.succeeded"),
    ], recover=[projected(text="hello")])
    assert error is None
    assert path == [("GET", "/api/info"), ("GET", ROOT), ("GET", "/api/event"),
                    ("POST", PROMPT), ("GET", MESSAGES)]
    assert [f["type"] for f in response] == ["Accepted", "TextDelta", "Completed"]
    assert response[1]["text"] == "hello"


def test_244_dropped_stream_reads_exact_receipt_and_adds_only_unseen_text(tmp_path):
    output, paths, error = exercise(tmp_path, broken=True, frames=[delivered(), text_delta("hello")],
                                    recover=[projected()[-1:], projected()])
    assert error is None
    assert paths.count(("POST", PROMPT)) == 1
    assert paths[-2:] == [("GET", MESSAGES), ("GET", MESSAGES)]
    assert [f["type"] for f in output] == ["Accepted", "TextDelta", "TextDelta", "Completed"]
    assert [f["text"] for f in output if f["type"] == "TextDelta"] == ["hello", " world"]


def test_244_never_attaches_another_users_idle_to_an_admitted_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(open_code, "_V2_RECEIPT_SECONDS", 0)
    intervening = [*projected(ident=OTHER), projected()[-1]]  # newer prompt before our terminal
    output, paths, error = exercise(tmp_path,
        frames=[delivered(), delivered(OTHER), event("session.execution.succeeded")],
        recover=[intervening])
    assert error is None
    assert paths.count(("POST", PROMPT)) == 1 and paths[-1] == ("GET", MESSAGES)
    assert [(f["type"], f.get("code")) for f in output] == [
        ("Accepted", None), ("Failed", "opencode_receipt_unverified")]


def test_244_terminal_before_matching_delivery_reconciles_without_latest_idle_guess(tmp_path, monkeypatch):
    monkeypatch.setattr(open_code, "_V2_RECEIPT_SECONDS", 0)
    output, paths, error = exercise(tmp_path, frames=[event("session.execution.succeeded")],
                                    recover=[projected(ident=OTHER)])
    assert error is None
    assert paths.count(("POST", PROMPT)) == 1
    assert output[-1]["type"] == "Failed"


def test_244_generic_terminal_after_delivery_is_only_a_read_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(open_code, "_V2_RECEIPT_SECONDS", 0)
    transcripts = [
        projected(ident=OTHER),
        [projected()[0], projected()[-1]],  # generic idle, no completed assistant for our user row
    ]
    for rows in transcripts:
        output, paths, error = exercise(tmp_path, frames=[delivered(), event("session.execution.succeeded")],
                                        recover=[rows])
        assert error is None
        assert paths.count(("POST", PROMPT)) == 1 and paths[-1] == ("GET", MESSAGES)
        assert output[-1]["type"] == "Failed"
        assert output[-1]["code"] == "opencode_receipt_unverified"


@pytest.mark.parametrize("bad", [ack(ident="not-a-message-id"), ack(session_id="ses_unrelated"),
                                 ack(kind="assistant"), httpx.Response(204)])
def test_244_invalid_success_response_does_not_invent_a_receipt_or_retry(tmp_path, bad):
    output, paths, error = exercise(tmp_path, response=bad)
    assert error is None
    assert [(f["type"],f["code"]) for f in output] == [("Failed","opencode_receipt_unverified")]
    assert paths.count(("POST", PROMPT)) == 1 and paths[-1] == ("POST", PROMPT)


def test_244_rejected_request_never_falls_back_to_other_wire_shape(tmp_path):
    output, paths, error = exercise(tmp_path, response=httpx.Response(400, json={
        "_tag":"InvalidRequestError","kind":"Payload","message":"fixture schema error"}))
    assert not output and isinstance(error,httpx.HTTPStatusError)
    assert paths.count(("POST", PROMPT)) == 1


def test_earlier_v2_keeps_its_nested_prompt_and_session_events(tmp_path):
    output, paths, error = exercise(tmp_path, version="2.0.0", response=httpx.Response(204),
                                    frames=[event("session.execution.succeeded")])
    assert error is None
    assert [f["type"] for f in output] == ["Accepted","Completed"]
    assert paths[-1] == ("POST",PROMPT)


def test_unverified_later_v2_stops_before_mutating_routes(tmp_path):
    output, paths, error = exercise(tmp_path, version="2.4.5")
    assert not output and isinstance(error,open_code.UnsupportedProtocol)
    assert paths == [("GET","/api/info")]
