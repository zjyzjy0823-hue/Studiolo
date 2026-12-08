"""Short-lived, authenticated LAN previews of an AgentNode's loopback HTTP service."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from inspect import signature
import logging
import secrets
import socket
import time
from urllib.parse import urlsplit

import httpx
import uvicorn
import websockets
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket


_TTL = 900
_MAX_REQUEST = 8 * 1024 * 1024
_HOP_HEADERS = {
    "authorization", "connection", "cookie", "expect", "forwarded", "host", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "proxy-connection", "referer", "set-cookie", "te", "trailer",
    "transfer-encoding", "upgrade", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
}
_LOG = logging.getLogger(__name__)
_NO_PROXY = {"proxy": None} if "proxy" in signature(websockets.connect).parameters else {}


class PreviewLifetime:
    def __init__(self, duration: float):
        self.deadline = time.monotonic() + duration
        self.revoked = asyncio.Event()

    @property
    def active(self) -> bool:
        return not self.revoked.is_set() and time.monotonic() < self.deadline

    async def wait(self) -> None:
        try:
            async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
                await self.revoked.wait()
        except TimeoutError:
            pass


class PreviewLifetimeGate:
    """Apply the same deadline to requests *and* already-established streams."""

    def __init__(self, app: ASGIApp, *, lifetime: PreviewLifetime):
        self.app, self.lifetime = app, lifetime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        started, ended = False, False

        async def guarded_send(event: Message) -> None:
            nonlocal started, ended
            if not self.lifetime.active:
                return
            kind = event["type"]
            if kind == "http.response.start":
                started = True
            elif kind == "websocket.close" or (kind == "http.response.body" and not event.get("more_body")):
                ended = True
            await send(event)

        work = expired = None
        try:
            if self.lifetime.active:
                work = asyncio.create_task(self.app(scope, receive, guarded_send))
                expired = asyncio.create_task(self.lifetime.wait())
                await asyncio.wait((work, expired), return_when=asyncio.FIRST_COMPLETED)
                if work.done() and self.lifetime.active:
                    await work
                    return
        finally:
            tasks = [task for task in (work, expired) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        if not ended:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            elif started:
                # No entity bytes cross the preview boundary after revocation.
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            else:
                await PlainTextResponse("Preview expired or unavailable", status_code=404)(scope, receive, send)


class PreviewStreamingResponse(StreamingResponse):
    def __init__(self, upstream: httpx.Response, client: httpx.AsyncClient, **kwargs):
        super().__init__(upstream.aiter_raw(), **kwargs)
        self.upstream, self.client = upstream, client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also release the upstream when cancelled between generator
            # iterations or when downstream left before response headers.
            try:
                await self.upstream.aclose()
            finally:
                await self.client.aclose()


def _make_app(host: str, public_port: int, target_port: int, tls: bool, ticket: str, lifetime: PreviewLifetime) -> Starlette:
    authority = f"{host}:{public_port}"
    origin = f"http://{authority}"
    cookie = f"studiolo_preview_{public_port}"
    upstream = httpx.URL(f"{'https' if tls else 'http'}://127.0.0.1:{target_port}")
    issued_cookie = secrets.token_urlsafe(32)
    ticket_used = False

    def matching_host(headers) -> bool:
        return headers.get("host") == authority and lifetime.active

    async def proxy(request: Request):
        nonlocal ticket_used
        if not matching_host(request.headers):
            return PlainTextResponse("Preview expired or unavailable", status_code=404)
        authorized = secrets.compare_digest(request.cookies.get(cookie, "").encode(), issued_cookie.encode())
        if request.url.path.startswith("/__studiolo_preview/"):
            correct_ticket = secrets.compare_digest(request.url.path.encode(), f"/__studiolo_preview/{ticket}".encode())
            if request.method != "GET" or not correct_ticket or (ticket_used and not authorized):
                return PlainTextResponse("Preview access required", status_code=403)
            response = RedirectResponse("/", status_code=303, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
            if not ticket_used:
                ticket_used = True
                response.set_cookie(cookie, issued_cookie, max_age=_TTL, httponly=True, samesite="lax")
            return response
        if not authorized:
            return PlainTextResponse("Preview access required", status_code=403)
        requesting_origin = request.headers.get("origin")
        if requesting_origin and requesting_origin != origin:
            return PlainTextResponse("Invalid preview origin", status_code=403)
        payload = bytearray()
        async for chunk in request.stream():
            payload.extend(chunk)
            if len(payload) > _MAX_REQUEST:
                return PlainTextResponse("Preview request is too large", status_code=413)
        if not lifetime.active:
            return PlainTextResponse("Preview expired or unavailable", status_code=404)
        raw = request.scope.get("raw_path") or b"/"
        if request.scope["query_string"]:
            raw += b"?" + request.scope["query_string"]
        headers = {key: value for key, value in request.headers.items() if key.lower() not in _HOP_HEADERS}
        if requesting_origin:
            headers["origin"] = str(upstream).rstrip("/")
        client = httpx.AsyncClient(trust_env=False, timeout=12)
        try:
            outgoing = client.build_request(request.method, upstream.copy_with(raw_path=raw), headers=headers, content=bytes(payload))
            received = await client.send(outgoing, stream=True)
        except httpx.HTTPError:
            await client.aclose()
            return PlainTextResponse("Node preview service is unavailable", status_code=502)
        except BaseException:
            await client.aclose()
            raise

        result_headers = {key: value for key, value in received.headers.items() if key.lower() not in _HOP_HEADERS}
        # A lease may end before all upstream bytes arrive. Send chunked when
        # a body is permitted, rather than promise a length we can't deliver.
        if request.method != "HEAD" and received.status_code not in (204, 304):
            result_headers.pop("content-length", None)
        result_headers.update({"referrer-policy": "no-referrer", "cache-control": "no-store"})
        location = result_headers.get("location")
        if location:
            try:
                parsed = urlsplit(location)
                if parsed.hostname in {"127.0.0.1", "localhost", "0.0.0.0", "::1"} and parsed.port == target_port:
                    result_headers["location"] = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            except ValueError:
                result_headers.pop("location", None)
        return PreviewStreamingResponse(received, client, status_code=received.status_code, headers=result_headers)

    async def socket_proxy(browser: WebSocket):
        if not matching_host(browser.headers) or browser.headers.get("origin") != origin or not secrets.compare_digest(
            browser.cookies.get(cookie, "").encode(), issued_cookie.encode()
        ):
            await browser.close(code=1008)
            return
        raw = browser.scope.get("raw_path") or b"/"
        if browser.scope["query_string"]:
            raw += b"?" + browser.scope["query_string"]
        target = upstream.copy_with(scheme="wss" if tls else "ws", raw_path=raw)
        try:
            async with websockets.connect(str(target), origin=str(upstream).rstrip("/"),
                                          subprotocols=browser.scope["subprotocols"] or None, max_size=_MAX_REQUEST,
                                          open_timeout=5, close_timeout=0.3, **_NO_PROXY) as service:
                await browser.accept(subprotocol=service.subprotocol)

                async def from_browser():
                    while True:
                        event = await browser.receive()
                        if event["type"] == "websocket.disconnect" or not lifetime.active:
                            return
                        await service.send(event["bytes"] if event.get("bytes") is not None else event["text"])

                async def from_service():
                    async for message in service:
                        if isinstance(message, bytes):
                            await browser.send_bytes(message)
                        else:
                            await browser.send_text(message)

                tasks = [asyncio.create_task(from_browser()), asyncio.create_task(from_service())]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, TimeoutError, websockets.WebSocketException):
            pass
        finally:
            try:
                await browser.close()
            except RuntimeError:
                pass

    routes = [Route("/{path:path}", proxy, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]),
              WebSocketRoute("/{path:path}", socket_proxy)]
    app = Starlette(routes=routes)
    app.add_middleware(PreviewLifetimeGate, lifetime=lifetime)
    return app


@dataclass
class Preview:
    server: uvicorn.Server
    task: asyncio.Task
    socket: socket.socket
    lifetime: PreviewLifetime

    def revoke(self) -> None:
        self.lifetime.revoked.set()
        self.server.should_exit = True


class PreviewServer(uvicorn.Server):
    def capture_signals(self):
        return nullcontext()


class PortPreviewManager:
    def __init__(self, *, guard_app=None) -> None:
        self._guard_app = guard_app
        self._leases: dict[tuple[str, str, int], Preview] = {}
        self._opening: dict[tuple[str, str, int], object] = {}

    async def open(self, provider: str, sid: str, host: str, target_port: int, tls: bool = False) -> str:
        key = (provider, sid, target_port)
        occupied = self._leases.keys() | self._opening.keys()
        if key not in occupied and len(occupied) >= 4:
            raise ValueError("节点已有 4 个端口预览，请等待其到期")
        reservation = self._opening[key] = object()
        try:
            return await self._open(key, reservation, host, target_port, tls)
        finally:
            if self._opening.get(key) is reservation:
                self._opening.pop(key)

    async def _open(self, key: tuple[str, str, int], reservation: object, host: str, target_port: int, tls: bool) -> str:
        async with asyncio.timeout(2):
            _, writer = await asyncio.open_connection("127.0.0.1", target_port)
            writer.close()
            await writer.wait_closed()
        if self._opening.get(key) is not reservation:
            raise ValueError("端口预览已关闭")
        previous = self._leases.pop(key, None)
        if previous:
            previous.revoke()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lease: Preview | None = None
        try:
            listener.bind((host, 0))
            port = listener.getsockname()[1]
            token = secrets.token_urlsafe(32)
            lifetime = PreviewLifetime(_TTL)
            app = _make_app(host, port, target_port, tls, token, lifetime)
            if self._guard_app:
                app = self._guard_app(app)
            server = PreviewServer(uvicorn.Config(app, log_level="warning", access_log=False,
                                                   proxy_headers=False, timeout_graceful_shutdown=2))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            lease = Preview(server, task, listener, lifetime)
            self._leases[key] = lease

            expiry = asyncio.get_running_loop().call_later(_TTL, lease.revoke)

            def cleanup(done: asyncio.Task):
                expiry.cancel()
                listener.close()
                if self._leases.get(key) is lease:
                    self._leases.pop(key)
                if not done.cancelled() and done.exception() is not None:
                    _LOG.error("LAN preview listener stopped unexpectedly")

            task.add_done_callback(cleanup)
            async with asyncio.timeout(2):
                while not server.started:
                    if task.done():
                        await task
                        raise OSError("Preview listener failed to start")
                    await asyncio.sleep(0.02)
            if not lifetime.active or self._opening.get(key) is not reservation:
                raise ValueError("端口预览已关闭")
            return f"http://{host}:{port}/__studiolo_preview/{token}"
        except BaseException:
            if lease is not None:
                lease.revoke()
            else:
                listener.close()
            raise

    async def close(self, session: tuple[str, str] | None = None) -> None:
        for key in tuple(self._opening):
            if session is None or key[:2] == session:
                self._opening.pop(key)
        previews = [preview for key, preview in self._leases.items() if session is None or key[:2] == session]
        for preview in previews:
            preview.revoke()
        await asyncio.gather(*(preview.task for preview in previews), return_exceptions=True)
