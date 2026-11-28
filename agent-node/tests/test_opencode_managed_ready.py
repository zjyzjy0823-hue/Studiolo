import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters import opencode
from agent_node.adapters.opencode import OpenCodeAdapter


class UnreadableBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield pytest.fail("readiness checks must not read the response body")


@pytest.mark.parametrize("prefix", ["", "/api"])
def test_wait_serve_ready_retries_provider_until_json(tmp_path, monkeypatch, prefix):
    calls = []
    responses = iter([(503, "application/json"), (200, "text/html"), (200, "application/json; charset=utf-8")])

    def handle(request):
        calls.append((request.method, request.url.path))
        status, content_type = next(responses)
        return httpx.Response(status, headers={"content-type": content_type}, stream=UnreadableBody())

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(handle))
    monkeypatch.setattr(adapter, "_probe_api_prefix", AsyncMock(return_value=prefix))
    monkeypatch.setattr(opencode, "_SERVE_READY_POLL_SECONDS", 0)

    asyncio.run(adapter._wait_serve_ready())

    assert calls == [("GET", f"{prefix}/provider")] * 3


def test_wait_serve_ready_falls_back_to_global_health_on_provider_404(tmp_path, monkeypatch):
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(404 if request.url.path == "/provider" else 200, stream=UnreadableBody())

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(handle))
    monkeypatch.setattr(adapter, "_probe_api_prefix", AsyncMock(return_value=""))

    asyncio.run(adapter._wait_serve_ready())

    assert paths == ["/provider", "/global/health"]


def test_wait_serve_ready_times_out_during_request(tmp_path, monkeypatch):
    paths = []

    async def handle(request):
        paths.append(request.url.path)
        await asyncio.Event().wait()
        pytest.fail("the readiness deadline should cancel the request")

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(handle))
    monkeypatch.setattr(adapter, "_probe_api_prefix", AsyncMock(return_value=""))
    monkeypatch.setattr(opencode, "_SERVE_READY_TIMEOUT_SECONDS", 0.05)

    assert asyncio.run(adapter._wait_serve_ready()) is None
    assert paths == ["/provider"]


@pytest.mark.parametrize("startup_probes", [("",), (None,) * 25], ids=["detected", "exhausted"])
def test_ensure_managed_serve_waits_after_startup_poll(tmp_path, monkeypatch, startup_probes):
    adapter = OpenCodeAdapter((tmp_path,), auto_start=True)
    proc = SimpleNamespace(returncode=None)
    spawn = AsyncMock(return_value=proc)
    probe = AsyncMock(side_effect=[None, *startup_probes])
    wait_ready = AsyncMock()
    monkeypatch.setattr(opencode.shutil, "which", lambda _command: "/fake/opencode")
    monkeypatch.setattr(opencode.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(opencode.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(adapter, "_probe_api_prefix", probe)
    monkeypatch.setattr(adapter, "_wait_serve_ready", wait_ready)

    asyncio.run(adapter._ensure_managed_serve())

    spawn.assert_awaited_once()
    assert adapter._managed_proc is proc
    assert probe.await_count == 1 + len(startup_probes)
    wait_ready.assert_awaited_once_with()


def test_ensure_managed_serve_leaves_existing_external_serve_alone(tmp_path, monkeypatch):
    adapter = OpenCodeAdapter((tmp_path,), auto_start=True)
    spawn = AsyncMock()
    wait_ready = AsyncMock()
    monkeypatch.setattr(opencode.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(adapter, "_probe_api_prefix", AsyncMock(return_value=""))
    monkeypatch.setattr(adapter, "_wait_serve_ready", wait_ready)

    asyncio.run(adapter._ensure_managed_serve())

    spawn.assert_not_awaited()
    wait_ready.assert_not_awaited()
