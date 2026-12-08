import asyncio

import httpx
import pytest

from agent_node.port_preview import PortPreviewManager


def test_loopback_preview_redeems_ticket_once_and_keeps_upstream_private():
    async def run():
        records: list[str] = []

        async def upstream(reader, writer):
            try:
                content = await reader.readuntil(b"\r\n\r\n")
                records.append(content.decode())
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\nSet-Cookie: upstream=private\r\nConnection: close\r\n\r\nNODE_PREVIEW")
                await writer.drain()
            except asyncio.IncompleteReadError:
                pass  # The preview manager probes TCP before opening the lease.
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        manager = PortPreviewManager()
        async with server:
            try:
                target = server.sockets[0].getsockname()[1]
                link = await manager.open("mock", "preview", "127.0.0.1", target)
                origin = str(httpx.URL(link).copy_with(path="/"))
                async with httpx.AsyncClient(trust_env=False) as client, httpx.AsyncClient(trust_env=False) as other:
                    assert (await client.get(origin)).status_code == 403
                    assert (await client.get(link)).status_code == 303
                    assert (await other.get(link)).status_code == 403
                    response = await client.get(origin + "assets/test?hello=world", headers={"Authorization": "Bearer must-not-forward"})
                    assert response.text == "NODE_PREVIEW"
                    assert "set-cookie" not in response.headers
                    assert records[0].startswith("GET /assets/test?hello=world ")
                    assert "authorization:" not in records[0].lower() and "cookie:" not in records[0].lower()
                    assert (await client.post(origin, headers={"Origin": "https://elsewhere.invalid"})).status_code == 403
                    assert (await client.get(link)).status_code == 303
                    assert len(records) == 1
            finally:
                await manager.close()

    asyncio.run(run())


def test_active_http_stream_observes_deadline_and_closes_upstream(monkeypatch):
    from agent_node import port_preview
    monkeypatch.setattr(port_preview, "_TTL", 2)

    async def run():
        completed = asyncio.Event()

        async def upstream(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2000\r\n\r\nFixture started")
                await writer.drain()
                await reader.read()  # An already-open service awaits work beyond the lease.
                completed.set()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(upstream, "127.0.0.1", 0)
        manager = PortPreviewManager()
        async with upstream:
            try:
                target = upstream.sockets[0].getsockname()[1]
                link = await manager.open("mock", "deadline", "127.0.0.1", target)
                origin = str(httpx.URL(link).copy_with(path="/"))
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    assert (await client.get(link)).status_code == 303
                    async with client.stream("GET", origin) as response:
                        response.raise_for_status()
                        stream = response.aiter_raw()
                        assert await anext(stream) == b"Fixture started"
                        # End at the lease rather than waiting for service EOF.
                        assert [packet async for packet in stream] == []
                    await asyncio.wait_for(completed.wait(), 1)
                await asyncio.sleep(.15)
                async with httpx.AsyncClient(trust_env=False, timeout=2) as later:
                    try:
                        replay = await later.get(link)
                    except httpx.ConnectError:
                        pass  # Expiry also shuts down the listener.
                    else:
                        assert replay.status_code == 404
            finally:
                await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("lifecycle", ["replace_close", "deadline"])
def test_open_websocket_obeys_preview_lease(monkeypatch, lifecycle):
    import websockets

    if lifecycle == "deadline":
        from agent_node import port_preview
        monkeypatch.setattr(port_preview, "_TTL", 2)

    async def run():
        active = asyncio.Queue()
        ended = asyncio.Queue()

        async def upstream(socket):
            await active.put(socket)
            try:
                async for message in socket:
                    await socket.send(f"Fixture: {message}")
            finally:
                await ended.put(socket)

        async with websockets.serve(upstream, "127.0.0.1", 0) as server:
            target = server.sockets[0].getsockname()[1]
            manager = PortPreviewManager()
            async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
                async def connect(sid):
                    ticket = await manager.open("mock", sid, "127.0.0.1", target)
                    base = httpx.URL(ticket).copy_with(path="/")
                    assert (await client.get(ticket)).status_code == 303
                    cookies = {"Cookie": f"studiolo_preview_{base.port}={client.cookies[f'studiolo_preview_{base.port}']}"}
                    ws = await websockets.connect(str(base.copy_with(scheme="ws")),
                                                  origin=str(base).rstrip("/"), additional_headers=cookies, proxy=None)
                    server_socket = await asyncio.wait_for(active.get(), 2)
                    await ws.send("hello")
                    assert await asyncio.wait_for(ws.recv(), 2) == "Fixture: hello"
                    return ws, server_socket

                async def verify_revoked(ws, socket):
                    try:
                        await asyncio.wait_for(ws.recv(), 4)
                    except websockets.ConnectionClosed as result:
                        assert result.rcvd is not None and result.rcvd.code == 1008
                    else:
                        assert False, "revoked stream retained its read capability"
                    assert await asyncio.wait_for(ended.get(), 2) is socket

                try:
                    a, old_a = await connect("A")
                    if lifecycle == "deadline":
                        await verify_revoked(a, old_a)
                        return
                    b, b_source = await connect("B")
                    replacement, new_a = await connect("A")
                    await verify_revoked(a, old_a)
                    await manager.close(("mock", "A"))
                    await verify_revoked(replacement, new_a)
                    await b.send("still active")
                    assert await asyncio.wait_for(b.recv(), 2) == "Fixture: still active"
                    await manager.close()
                    await verify_revoked(b, b_source)
                finally:
                    await manager.close()

    asyncio.run(run())


def test_session_close_fences_an_in_flight_open(monkeypatch):
    async def run():
        entered, finish = asyncio.Event(), asyncio.Event()
        original = asyncio.open_connection

        async def held_probe(host, port):
            entered.set()
            await finish.wait()
            return await original(host, port)

        async def upstream(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        manager = PortPreviewManager()
        monkeypatch.setattr(asyncio, "open_connection", held_probe)
        async with server:
            target = server.sockets[0].getsockname()[1]
            opening = asyncio.create_task(manager.open("mock", "closing", "127.0.0.1", target))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await manager.close(("mock", "closing"))
                finish.set()
                try:
                    await asyncio.wait_for(opening, 2)
                except ValueError as error:
                    assert "已关闭" in str(error)
                else:
                    assert False, "a canceled open minted a preview lease"
                assert not manager._leases and not manager._opening
            finally:
                finish.set()
                await asyncio.gather(opening, return_exceptions=True)
                await manager.close()

    asyncio.run(run())
