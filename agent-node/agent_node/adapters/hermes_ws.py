"""Hermes dashboard/gateway JSON-RPC over WebSocket."""

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from inspect import signature
from ipaddress import ip_address
import json
import logging
from math import isfinite
from pathlib import Path
import re
import socket
from shlex import quote as quote_arg
from time import monotonic, time
from typing import Any
from urllib.parse import SplitResult, quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import httpx
import websockets
from websockets.asyncio.client import ClientConnection

from ..config import (
    HermesManagedNativeConfig, HermesMediaConfig, PathOutsideAllowedRootsError, ensure_allowed_path,
)
from ..hermes_media import transcript_attachment_paths
from ..hermes_process import annotate_background_history, started_background_process
from ..session_events import (
    DEFAULT_WINDOW_MESSAGES, DEFAULT_WINDOW_TURNS, MAX_SESSION_SEQ, fold, window_snapshot,
)
from .base import (
    AdapterProbe, ApprovalCallback, EventEmitter, build_todo_updated_event,
    build_token_usage_event, build_tool_call_update, compaction_frame, compaction_record,
    extract_usage_counts, merge_prompt_with_attachments, prepare_session_dir,
)
from .base import safe_token_int
from .hermes import HermesAdapter, _gateway_history, _hermes_context, _HISTORY_LIMIT
from . import hermes_native
from .hermes_replay import merge_transcript_snapshot, normalize_gateway_replay, transcript_compaction
from .jsonrpc import JsonRpcError


_LOG = logging.getLogger(__name__)
_TRANSPORT_ERRORS = (OSError, TimeoutError, websockets.WebSocketException)
_TOKEN_SCRIPT = re.compile(r'window\.__HERMES_SESSION_TOKEN__\s*=\s*("(?:[^"\\]|\\.)*")')
_SESSION_RUNNING_TTL = 2.0
_SESSION_RUNNING_TIMEOUT = 3.0
_SESSION_RESUME_TTL = 300.0
_SESSION_RESUME_TIMEOUT = 5.0
_STEER_REFUSALS = ("session_idle", "stale_generation", "steer_unavailable")


def _control_identify(path: Path, timeout: float = 1.5) -> str | None:
    """向 gateway.sock 发 identify，返回 api_origin（canonical 网关端口是临时的）。"""
    unix = getattr(socket, "AF_UNIX", None)
    if unix is None:
        return None
    with socket.socket(unix, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(json.dumps({"protocol": 1, "verb": "identify", "id": 1}).encode() + b"\n")
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    line = buf.split(b"\n", 1)[0].strip()
    if not line:
        return None
    payload = json.loads(line)
    result = payload.get("result") if isinstance(payload, dict) else None
    origin = result.get("api_origin") if isinstance(result, dict) else None
    return origin if isinstance(origin, str) and origin else None


def _authority_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _discovered_control_port(origin: str | None, configured: SplitResult) -> int | None:
    # A control response is only a port hint for the locally configured gateway.
    # Check the raw URL, too: urlsplit drops some control chars and empty ?/#.
    if not isinstance(origin, str) or not origin or re.search(r"[\s\x00-\x1f\x7f?#\\]", origin):
        return None
    try:
        base = urlsplit(origin)
        port = base.port
    except ValueError:
        return None
    host = base.hostname
    if (
        not port or not host or host != configured.hostname or base.scheme != configured.scheme
        or base.path not in (configured.path, configured.path + "/") or base.username is not None
        or base.netloc.rpartition(":")[0].lower() != _authority_host(host).lower()
    ):
        return None
    return port


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class ProviderError(RuntimeError):
    """A Hermes provider request could not be completed."""

    def __init__(self, message: str, *, code: str = "provider_error") -> None:
        super().__init__(message)
        self.code = code


class ResumeTimeoutError(TimeoutError):
    """Raised when Hermes session.resume exceeds the configured timeout."""

    code = "session_resume_timeout"


class _GatewayConnection:
    """Correlate RPCs on one physical connection, with a dedicated receive loop."""

    def __init__(self, socket: ClientConnection, on_frame: Callable[[dict[str, Any]], None]) -> None:
        self.socket = socket
        self.on_frame = on_frame
        self.ready: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.next_id = 0

    async def write(self, frame: dict[str, Any]) -> None:
        try:
            await self.socket.send(json.dumps({"jsonrpc": "2.0", **frame}))
        except websockets.ConnectionClosed:
            raise ConnectionError("Hermes WebSocket disconnected") from None

    async def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 15) -> dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        reply = asyncio.get_running_loop().create_future()
        self.pending[rid] = reply
        try:
            async with asyncio.timeout(timeout):
                await self.write({"id": rid, "method": method, "params": params or {}})
                return await reply
        finally:
            self.pending.pop(rid, None)
            if reply.done() and not reply.cancelled():
                reply.exception()
            else:
                reply.cancel()

    async def read(self) -> None:
        try:
            async for raw in self.socket:
                # The gateway sends one object per frame, with optional trailing newline.
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    continue
                if "method" in frame:
                    params = frame.get("params") or {}
                    if frame["method"] == "event" and params.get("type") == "gateway.ready":
                        if not self.ready.done():
                            self.ready.set_result(params.get("payload") or {})
                    else:
                        self.on_frame(frame)
                    continue
                reply = self.pending.get(frame.get("id"))
                if reply is None or reply.done():
                    continue
                if error := frame.get("error"):
                    reply.set_exception(JsonRpcError(error.get("code", -1), error.get("message", "RPC error")))
                else:
                    result = frame.get("result")
                    reply.set_result(result if isinstance(result, dict) else {})
        finally:
            for reply in (self.ready, *self.pending.values()):
                if not reply.done():
                    reply.set_exception(ConnectionError("Hermes WebSocket disconnected"))


@dataclass
class _Session:
    stored_id: str
    runtime_id: str = ""
    connection: _GatewayConnection | None = None
    interactive_connection: _GatewayConnection | None = None
    epoch: str = ""
    seq: int = 0
    generation: int | None = None
    info: dict[str, Any] = field(default_factory=dict)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    held: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class _SessionRunningState:
    running: bool
    runtime_id: str
    turn_started_at: float | None
    expires_at: float
    connection: _GatewayConnection | None = None
    execution_generation: int | None = None
    cwd: str | None = None


@dataclass(frozen=True)
class _ResumeCacheEntry:
    result: dict[str, Any]
    connection: _GatewayConnection
    expires_at: float


@dataclass
class _Turn:
    request_id: str
    emit: EventEmitter
    approve: ApprovalCallback
    events: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    admitted: asyncio.Event = field(default_factory=asyncio.Event)
    admission_id: str = ""
    generation: int | None = None
    baseline: dict[str, int] | None = None
    text: str = ""
    thought: str = ""
    reply_tail: str = ""
    reply_offsets: dict[tuple[str, int], int] = field(default_factory=dict)
    legacy_queued: bool = False
    approvals: dict[str, str] = field(default_factory=dict)
    approval_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    compaction_card_sent: bool = False


def _usage_counts(raw: dict[str, Any]) -> dict[str, int]:
    return extract_usage_counts({
        **raw, "cache_read_input_tokens": raw.get("cache_read_tokens") or raw.get("cache_read"),
    })


def _transcript_history(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold Hermes display tool rows into assistant parts using the existing Fleet shape."""
    history: deque[dict[str, Any]] = deque()
    for row in annotate_background_history(rows):
        role = row.get("role")
        rid = row.get("row_id", row.get("id"))
        if row.get("row_kind") == "compaction":
            history.append(transcript_compaction(row))
            continue
        if role == "tool":
            call_id = str(row.get("tool_call_id") or rid or f"tool-{len(history)}")
            tool = {"callId": call_id, "name": row.get("name") or "tool", "input": row.get("args"),
                    "detail": row.get("context"), "status": "completed", "output": _tool_output(row.get("content"))}
            for field in ("processId", "processExitCode"):
                if field in row:
                    tool[field] = row[field]
            HermesAdapter._record_history_update(history, "tool_call_update", None, tool, None)
            if history and (episode := row.get("episodeId")):
                # Attach the link to the assistant that actually owns the call, not a nearby row.
                for message in reversed(history):
                    if message["role"] == "user":
                        break
                    if any(t["callId"] == call_id for t in message.get("toolCalls", [])):
                        message["episodeId"] = episode
                        break
            continue
        history.extend(_gateway_history([{**row, "id": rid, "thought": row.get("reasoning") or row.get("thought")}], annotated=True))
    return list(history)


def _tool_output(value: Any) -> str | None:
    if isinstance(value, str) or value is None:
        return value
    return json.dumps(value, ensure_ascii=False)


class _NativeWebSocket(websockets.connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # No native bootstrap ticket may leave the verified loopback listener.
        return exc


class HermesWsAdapter(HermesAdapter):
    """Keep Hermes' public adapter contract, including daemon type checks and REST CronPort."""

    def __init__(
        self, allowed_roots: tuple[Path, ...], *, command: str = "hermes", mode: str = "acp",
        serve_url: str | None = None, api_key: str | None = None, ws_url: str | None = None,
        ws_port: int | str | None = None, token_file: str | Path | None = None, token: str | None = None,
        media: HermesMediaConfig | None = None, control_socket: str | Path | None = None,
        managed_native: HermesManagedNativeConfig | None = None,
    ) -> None:
        if managed_native is not None and any(value is not None for value in (
            serve_url, api_key, ws_url, ws_port, token_file, token, media, control_socket,
        )):
            raise ValueError("Hermes managed native transport cannot use Dashboard credentials or endpoints")
        super().__init__(allowed_roots, command=command, mode=mode, serve_url=serve_url, api_key=api_key)
        self._managed_native = managed_native
        self._native_runtime: hermes_native.Runtime | None = None
        if ws_url is None:
            if ws_port is not None:
                ws_url = f"ws://127.0.0.1:{int(ws_port)}/api/ws"
            elif base_url := serve_url or (media.base_url if media else None):
                base = urlsplit(base_url)
                ws_url = urlunsplit(("wss" if base.scheme == "https" else "ws", base.netloc,
                                     base.path.rstrip("/") + "/api/ws", base.query, base.fragment))
            else:
                ws_url = "ws://127.0.0.1:9119/api/ws"
        url = urlsplit(ws_url)
        self._local = _loopback(url.hostname or "")
        if (url.scheme not in ("ws", "wss") or not url.hostname or url.username is not None
                or url.port == 0 or url.query or url.fragment or (url.scheme == "ws" and not self._local)):
            raise ValueError("Hermes WS requires a credential-free ws:// loopback or wss:// URL")
        if url.path.rstrip("/").endswith("/api/ws"):
            prefix = url.path.rstrip("/")[:-len("/api/ws")]
        else:
            prefix = url.path.rstrip("/")
        self._ws_url = urlunsplit((url.scheme, url.netloc, prefix + "/api/ws", "", ""))
        self._http_base = urlunsplit(("https" if url.scheme == "wss" else "http", url.netloc, prefix, "", ""))
        self._configured_control_base = urlsplit(self._http_base) if self._local else None
        self._token_file = Path(token_file).expanduser() if token_file else (
            media.token_file if media and media.base_url.rstrip("/") == self._http_base else None
        )
        self._token = token or (api_key if serve_url and serve_url.rstrip("/") == self._http_base else None)
        self._control_socket = Path(control_socket).expanduser() if control_socket else None
        self._dashboard_token: str | None = None
        self._socket_task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._connection: _GatewayConnection | None = None
        self._canonical = False
        self._epoch = ""
        self._closed = False
        self._last_error = ""
        self._sessions: dict[str, _Session] = {}
        self._runtime_sessions: dict[str, str] = {}
        self._active: dict[str, _Turn] = {}
        self._seen_compactions: dict[str, set[str]] = {}
        self._transcript_available = True
        self.on_session_event: Callable[[str, dict[str, Any]], None] | None = None
        self._session_running_cache: dict[str, _SessionRunningState] = {}
        self._session_running_probes: dict[str, asyncio.Task[_SessionRunningState]] = {}
        self._resume_cache: dict[tuple[str, bool], _ResumeCacheEntry] = {}
        self._resume_inflight: dict[tuple[int, str, bool], asyncio.Task[dict[str, Any]]] = {}

    async def _credentials(self) -> tuple[str, list[str] | None]:
        async with httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            token = self._token
            if self._token_file:
                token = (await asyncio.to_thread(self._token_file.read_text, encoding="utf-8-sig")).strip()
                if not token:
                    raise ValueError("Hermes WebSocket token file is empty")
            if token:
                response = await client.post(f"{self._http_base}/api/auth/ws-ticket",
                                             headers={"Authorization": f"Bearer {token}"}, json={})
                if response.is_success:
                    ticket = response.json().get("ticket")
                    if isinstance(ticket, str) and ticket:
                        self._dashboard_token = token
                        return self._ws_url, ["hermes-gateway-v1", f"hermes-gateway-ticket.{ticket}"]
                if not self._local:
                    raise ConnectionError(f"Hermes WebSocket ticket request failed (HTTP {response.status_code})")
            elif self._local:
                response = await client.get(self._http_base + "/")
                if response.is_success and (match := _TOKEN_SCRIPT.search(response.text)):
                    token = json.loads(match[1])
            self._dashboard_token = token
            return (f"{self._ws_url}?{urlencode({'token': token})}" if token else self._ws_url), None

    async def _heartbeat(self, connection: _GatewayConnection) -> None:
        while True:
            await asyncio.sleep(15)
            await connection.call("gateway.ping", timeout=10)

    @asynccontextmanager
    async def _dial(self) -> AsyncIterator[ClientConnection]:
        options: dict[str, Any] = {"open_timeout": 5, "close_timeout": 1, "max_size": 64 * 1024 * 1024}
        if self._local and "proxy" in signature(websockets.connect).parameters:
            options["proxy"] = None
        if self._managed_native is not None:
            runtime, protocols = await asyncio.to_thread(hermes_native.credentials, self._managed_native.profile_home)
            async with _NativeWebSocket(runtime.ws_url, subprotocols=protocols, **options) as sock:
                if sock.subprotocol != hermes_native.WS_PROTOCOL:
                    raise ConnectionError("Managed Hermes did not negotiate the native protocol")
                self._native_runtime = runtime
                try:
                    yield sock
                finally:
                    self._native_runtime = None
            return
        url, protocols = await self._credentials()
        async with AsyncExitStack() as stack:
            try:
                socket = await stack.enter_async_context(websockets.connect(url, subprotocols=protocols, **options))
            except websockets.InvalidStatus as exc:
                # A non-gated standalone dashboard can expose the ticket route
                # yet accept only its local session token on this socket.
                if not (exc.response.status_code == 403 and protocols and self._local and self._dashboard_token):
                    raise
                query = urlencode({"token": self._dashboard_token})
                socket = await stack.enter_async_context(websockets.connect(f"{self._ws_url}?{query}", **options))
            yield socket

    async def _refresh_control_origin(self) -> None:
        configured = self._configured_control_base
        if self._control_socket is None or configured is None or not configured.hostname:
            return
        try:
            origin = await asyncio.to_thread(_control_identify, self._control_socket)
        except (OSError, ValueError, RecursionError):
            return
        port = _discovered_control_port(origin, configured)
        if port is None:
            return
        # Rebuild both URLs from the pinned identity, never from the discovered authority/path.
        netloc = f"{_authority_host(configured.hostname)}:{port}"
        ws_scheme = "wss" if configured.scheme == "https" else "ws"
        self._ws_url = urlunsplit((ws_scheme, netloc, configured.path + "/api/ws", "", ""))
        self._http_base = urlunsplit((configured.scheme, netloc, configured.path, "", ""))

    async def _serve(self) -> None:
        delay = 1
        while not self._closed:
            try:
                await self._refresh_control_origin()
                async with self._dial() as socket:
                    connection = _GatewayConnection(socket, self._on_frame)
                    tasks = [asyncio.create_task(connection.read())]
                    try:
                        async with asyncio.timeout(10):
                            ready = await asyncio.shield(connection.ready)
                        if self._managed_native is not None:
                            runtime = self._native_runtime
                            if (runtime is None or ready.get("session_authority") is not True
                                    or not runtime.matches(await connection.call("runtime.describe", timeout=3))):
                                raise ConnectionError("Managed Hermes WebSocket authority did not match the native control peer")
                        self._canonical = bool(ready.get("session_authority"))
                        self._epoch = str(ready.get("replay_epoch") or "")
                        with suppress(JsonRpcError):
                            await connection.call("client.capabilities", {"server_requests": True})
                        self._connection = connection
                        tasks.append(asyncio.create_task(self._heartbeat(connection)))
                        for sid in sorted(self._sessions, key=lambda sid: sid not in self._active):
                            session = self._sessions.get(sid)
                            if session is not None and session.connection is not None:
                                await self._recover(connection, sid, session)
                        self._ready.set()
                        self._last_error = ""
                        delay = 1
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        self._ready.clear()
                        self._connection = None
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        if connection.ready.done() and not connection.ready.cancelled():
                            connection.ready.exception()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # WebSocket exceptions may contain the credential-bearing handshake URI.
                detail = f" (HTTP {exc.response.status_code})" if isinstance(exc, websockets.InvalidStatus) else ""
                self._last_error = f"{type(exc).__name__}{detail}"
                _LOG.debug("Hermes WebSocket retry in %ss after %s", delay, self._last_error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _online(self, *, timeout: float = 10) -> _GatewayConnection:
        if self._closed:
            raise ConnectionError("Hermes WebSocket adapter is closed")
        if self._socket_task is None:
            self._socket_task = asyncio.create_task(self._serve())
        try:
            async with asyncio.timeout(timeout):
                while self._connection is None or not self._ready.is_set():
                    await self._ready.wait()
                    if self._closed:
                        raise ConnectionError("Hermes WebSocket adapter is closed")
        except TimeoutError:
            detail = f" ({self._last_error})" if self._last_error else ""
            raise ConnectionError(f"Hermes WebSocket unavailable{detail}") from None
        return self._connection

    async def close(self) -> None:
        self._closed = True
        self._ready.set()
        probes = list(self._session_running_probes.values())
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
        self._session_running_probes.clear()
        self._session_running_cache.clear()
        resumes = list(self._resume_inflight.values())
        for task in resumes:
            task.cancel()
        await asyncio.gather(*resumes, return_exceptions=True)
        self._resume_inflight.clear()
        self._resume_cache.clear()
        for turn in self._active.values():
            turn.events.put_nowait({"type": "_failed", "payload": {"error": "Hermes WebSocket adapter closed"}})
            for task in turn.approval_tasks.values():
                task.cancel()
        if self._socket_task is not None:
            self._socket_task.cancel()
            await asyncio.gather(self._socket_task, return_exceptions=True)
            self._socket_task = None
        await super().close()

    async def session_running(self, *, session_id: str) -> bool | None:
        state = await self._session_running_state(session_id)
        return state.running if state and state.connection is not None else None

    async def _session_running_state(self, session_id: str, *, require_runtime: bool = False) -> _SessionRunningState | None:
        if self._closed:
            return None
        now = monotonic()
        cached = self._session_running_cache.get(session_id)
        if cached is not None and cached.expires_at > now and (cached.runtime_id or not require_runtime):
            return cached
        probe = self._session_running_probes.get(session_id)
        if probe is None:
            for sid, state in list(self._session_running_cache.items()):
                if state.expires_at <= now:
                    del self._session_running_cache[sid]
            probe = asyncio.create_task(self._probe_session_running(session_id))
            self._session_running_probes[session_id] = probe
        # A cancelled subscription must leave the shared probe available to other callers.
        return await asyncio.shield(probe)

    async def _probe_session_running(self, session_id: str) -> _SessionRunningState:
        try:
            async with asyncio.timeout(_SESSION_RUNNING_TIMEOUT):
                connection = await self._online()
                result = await connection.call(
                    "session.resume", {"session_id": session_id, "omit_messages": True},
                    timeout=_SESSION_RUNNING_TIMEOUT,
                )
            runtime_id = result.get("session_id")
            started_at = result.get("turn_started_at")
            generation = result.get("execution_generation")
            info = result.get("info")
            cwd = info.get("cwd") if isinstance(info, dict) else None
            if self._managed_native is not None:
                cwd = str(self._managed_workspace(cwd))
            if self.on_session_event and isinstance(runtime_id, str) and runtime_id and isinstance(cwd, str) and cwd:
                # A subscription's resume also attaches this connection to the live events.
                with suppress(PathOutsideAllowedRootsError):
                    ensure_allowed_path(cwd, self.allowed_roots)
                    session = self._sessions.setdefault(session_id, _Session(session_id))
                    if session.connection is not connection:
                        self._remember_snapshot(connection, session_id, session, result)
                        session.epoch = result.get("replay_epoch") or self._epoch
                        session.seq = result.get("last_sequence") or 0
            state = _SessionRunningState(
                running=bool(result.get("running")),
                runtime_id=runtime_id if isinstance(runtime_id, str) else "",
                turn_started_at=float(started_at) if type(started_at) in (float, int) and isfinite(started_at) else None,
                expires_at=monotonic() + _SESSION_RUNNING_TTL,
                connection=connection,
                execution_generation=generation if type(generation) is int else None,
                cwd=cwd if isinstance(cwd, str) else None,
            )
        except Exception as exc:
            _LOG.debug("Hermes session running probe unavailable: %s", type(exc).__name__)
            state = _SessionRunningState(False, "", None, monotonic() + _SESSION_RUNNING_TTL)
        finally:
            self._session_running_probes.pop(session_id, None)
        self._session_running_cache[session_id] = state
        return state

    def cached_turn_started_at(self, session_id: str) -> float | None:
        state = self._session_running_cache.get(session_id)
        return state.turn_started_at if state and state.expires_at > monotonic() else None

    def cached_running_sessions(self) -> set[str]:
        now = monotonic()
        return {sid for sid, state in self._session_running_cache.items() if state.expires_at > now and state.running}

    async def probe(self) -> AdapterProbe:
        caps = ("chat", "history", "approval", "worktree", "models", "cron", "files", "diff", "checkpoints",
                "todos", "context-usage", "context-compact", "session-model", "session-effort")
        version = "gateway-ws"
        if self._managed_native is not None:
            caps = ("chat", "history")
            version = "gateway-ws-managed-native-text"
        try:
            connection = await self._online(timeout=3)
            await connection.call("gateway.ping", timeout=3)
            status = "ready"
        except (*_TRANSPORT_ERRORS, JsonRpcError):
            status = "unavailable"
        return AdapterProbe(provider=self.provider, version=version, status=status, capabilities=caps)

    def _on_frame(self, frame: dict[str, Any]) -> None:
        params = frame.get("params") or {}
        sid = self._runtime_sessions.get(params.get("session_id"))
        if sid is None:
            if "id" in frame and self._connection is not None:
                asyncio.create_task(self._decline(self._connection, frame["id"]))
            return
        session = self._sessions[sid]
        if session.held is not None:
            session.held.append(frame)
        elif frame["method"] == "event" and params.get("type") == "session.replay_gap":
            if self._connection is not None:
                asyncio.create_task(self._connection.socket.close())
        else:
            self._deliver(sid, session, frame)

    def _deliver(self, sid: str, session: _Session, frame: dict[str, Any]) -> None:
        params = frame["params"]
        if frame["method"] != "event":
            if frame["method"] == "approval" and (turn := self._active.get(sid)):
                turn.events.put_nowait({"type": "approval.request", "payload": params, "rpc_id": frame["id"]})
            elif "id" in frame and self._connection is not None:
                asyncio.create_task(self._decline(self._connection, frame["id"]))
            return
        epoch = params.get("replay_epoch") or self._epoch
        if epoch != session.epoch:
            session.epoch, session.seq = epoch, 0
        if isinstance(seq := params.get("seq"), int):
            if seq <= session.seq:
                return
            session.seq = seq
        turn = self._active.get(sid)
        if params.get("type") == "session.info" and turn is None:
            # Apply metadata in the reader before resolving subsequent RPCs. No callback
            # may block this loop or make an RPC of its own.
            previous = self.session_effort_fields(sid)
            self._remember_info(sid, session, params.get("payload") or {})
            current = self.session_effort_fields(sid)
            if current != previous and self.on_effort_update:
                asyncio.create_task(self._notify_effort(sid, current))
        if turn is not None:
            turn.events.put_nowait(params)
            # The prompt handler owns model/tool frames, but process activity has
            # an independent lifetime even while a local prompt is still running.
            if self._session_cwds.get(sid) is not None and self.on_session_event and (
                params.get("type") == "agent.terminal.output"
                or (params.get("type") == "status.update" and isinstance(params.get("payload"), dict)
                    and params["payload"].get("kind") == "process")
            ):
                self.on_session_event(sid, params)
        elif self._session_cwds.get(sid) is not None and (callback := self.on_session_event):
            if params.get("type") in ("session.info", "session.usage"):
                payload = params.get("payload") or {}
                usage = payload.get("usage")
                if context := self._context({**payload, **usage} if isinstance(usage, dict) else payload):
                    self._context_usage[sid] = context
            callback(sid, params)

    async def _notify_effort(self, sid: str, current: dict[str, Any]) -> None:
        if callback := self.on_effort_update:
            with suppress(OSError, websockets.ConnectionClosed):
                await callback({"type": "ContextUsage", "provider": self.provider, "sessionId": sid,
                                **current, **self.session_model_fields(sid)})

    @staticmethod
    async def _decline(connection: _GatewayConnection, rid: Any) -> None:
        with suppress(ConnectionError):
            await connection.write({"id": rid, "error": {"code": -32601, "message": "Unsupported client request"}})

    def _managed_workspace(self, gateway_cwd: Any) -> Path:
        native = self._managed_native
        assert native is not None
        if gateway_cwd not in (None, "", str(native.profile_home)) or (
            native.workspace.resolve(strict=True) != native.workspace
        ):
            raise PathOutsideAllowedRootsError("Hermes managed profile workspace did not match")
        return ensure_allowed_path(native.workspace, self.allowed_roots)

    def _remember_info(self, sid: str, session: _Session, info: dict[str, Any]) -> None:
        if self._managed_native is not None:
            self._session_cwds[sid] = None
            info = {**info, "cwd": str(self._managed_workspace(info.get("cwd")))}
        session.info.update(info)
        model = info.get("model")
        provider = info.get("provider") or session.info.get("provider")
        if isinstance(model, str) and model:
            self._model_by_session[sid] = f"{provider}:{model}" if provider else model
        if isinstance(effort := info.get("reasoning_effort"), str):
            self._effort_current[sid] = effort if effort and effort != "default" else None
        if isinstance(cwd := info.get("cwd"), str) and cwd:
            self._session_cwds[sid] = None
            with suppress(PathOutsideAllowedRootsError):
                self._session_cwds[sid] = ensure_allowed_path(cwd, self.allowed_roots)

    def _remember_snapshot(self, connection: _GatewayConnection, sid: str, session: _Session,
                           result: dict[str, Any]) -> None:
        runtime_id = result.get("session_id")
        if not isinstance(runtime_id, str) or not runtime_id:
            raise ValueError("Hermes 未返回会话 ID")
        if session.runtime_id != runtime_id and self._runtime_sessions.get(session.runtime_id) == sid:
            self._runtime_sessions.pop(session.runtime_id)
        session.runtime_id = runtime_id
        session.stored_id = result.get("stored_session_id") or result.get("session_key") or session.stored_id or runtime_id
        session.connection = connection
        session.generation = result.get("execution_generation")
        self._runtime_sessions[runtime_id] = sid
        self._remember_info(sid, session, result.get("info") or {})
        self._require_cwd(sid)

    def _require_cwd(self, sid: str) -> Path:
        cwd = self._session_cwds.get(sid)
        if cwd is None:
            raise PathOutsideAllowedRootsError("Hermes 会话目录不在节点允许范围内")
        return ensure_allowed_path(cwd, self.allowed_roots)

    async def _resume(
        self, connection: _GatewayConnection, sid: str, session: _Session, *, lazy: bool = True,
    ) -> dict[str, Any]:
        now = monotonic()
        cached = self._resume_cache.get((sid, lazy))
        if cached is not None and cached.connection is connection and cached.expires_at > now:
            self._remember_snapshot(connection, sid, session, cached.result)
            return deepcopy(cached.result)

        key = (id(connection), sid, lazy)
        inflight = self._resume_inflight.get(key)
        if inflight is None or inflight.done():
            inflight = asyncio.create_task(self._do_resume(connection, sid, session, key, lazy=lazy))
            inflight.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._resume_inflight[key] = inflight
        result = await asyncio.shield(inflight)
        return deepcopy(result)

    async def _do_resume(
        self, connection: _GatewayConnection, sid: str, session: _Session, key: tuple[int, str, bool],
        *, lazy: bool = True,
    ) -> dict[str, Any]:
        params = {"session_id": session.stored_id, "omit_messages": True}
        if not self._canonical:
            params["lazy"] = lazy
        try:
            async with asyncio.timeout(_SESSION_RESUME_TIMEOUT):
                result = await connection.call("session.resume", params, timeout=_SESSION_RESUME_TIMEOUT)
        except TimeoutError as exc:
            raise ResumeTimeoutError(
                f"Hermes session.resume timed out after {_SESSION_RESUME_TIMEOUT:g}s"
            ) from exc
        except JsonRpcError as exc:
            # canonical：会话正被另一个运行时（如桌面面板）的回合租约持有
            if getattr(exc, "code", None) == 4001 and "runtime_coordination_required" in str(exc):
                raise ProviderError(
                    "会话正在另一处运行，等当前回合结束后再打开", code="session_busy_elsewhere",
                ) from exc
            raise
        finally:
            if self._resume_inflight.get(key) is asyncio.current_task():
                self._resume_inflight.pop(key, None)
        self._remember_snapshot(connection, sid, session, result)
        now = monotonic()
        for cache_key, entry in list(self._resume_cache.items()):
            if entry.expires_at <= now:
                del self._resume_cache[cache_key]
        self._resume_cache[sid, lazy] = _ResumeCacheEntry(deepcopy(result), connection, now + _SESSION_RESUME_TTL)
        return result

    async def _session(self, connection: _GatewayConnection, sid: str, *, lazy: bool = True) -> _Session:
        session = self._sessions.setdefault(sid, _Session(sid))
        attached = session.connection is connection
        needs_interactive_resume = not lazy and not self._canonical and session.interactive_connection is not connection
        if not attached or needs_interactive_resume:
            # An attachment created for history or probing still needs an interactive resume.
            previous_runtime_id = session.runtime_id
            result = await self._resume(connection, sid, session, lazy=lazy)
            epoch = result.get("replay_epoch") or self._epoch
            if not attached or previous_runtime_id != session.runtime_id or epoch != session.epoch:
                session.epoch = epoch
                session.seq = result.get("last_sequence") or 0
        self._require_cwd(sid)
        if not lazy:
            session.interactive_connection = connection
        return session

    async def _session_list(self, session_id: str, method: str, *list_fields: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(40):
                connection = await self._online()
                async with self._history_lock:
                    session = await self._session(connection, session_id)
                result = await connection.call(method, {"session_id": session.runtime_id})
        except ResumeTimeoutError as exc:
            raise ProviderError(str(exc), code=exc.code) from exc
        except JsonRpcError as exc:
            raise ProviderError(f"Hermes {method}: {exc.message}") from exc
        except PathOutsideAllowedRootsError as exc:
            raise ProviderError(str(exc)) from exc
        except (*_TRANSPORT_ERRORS, KeyError, TypeError, ValueError) as exc:
            raise ProviderError(f"Hermes {method} failed ({type(exc).__name__})") from exc
        if any(not isinstance(result.get(field), list) for field in list_fields):
            raise ProviderError(f"Hermes {method} returned an invalid result")
        return result

    async def processes(self, session_id: str) -> dict[str, Any]:
        return await self._session_list(session_id, "process.list", "processes")

    async def subagents(self, session_id: str) -> dict[str, Any]:
        return await self._session_list(session_id, "subagent.list", "subagents", "delegations")

    async def read_session_replay(
        self, session_id: str, *, epoch: str | None, last_seq: int, limit: int,
        before_cursor: str | None = None, page_limit: int | None = None,
        compactions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """An absent ready epoch permits the daemon to read its local side log."""
        try:
            connection = await self._online()
        except ConnectionError:
            if not self._epoch:
                return None
            raise
        if not self._epoch:
            return None
        session = await self._session(connection, session_id)
        rows = await self._read_snapshot_transcript(session.stored_id) if epoch is None else None
        # The standalone gateway uses the ready epoch. The session authority owns
        # a separate replay epoch per session and sends it on resume and replay.
        current_epoch = (session.epoch if self._canonical else self._epoch) or self._epoch
        # Both RPCs start at the same retained boundary so they can reconstruct
        # the same turn context and normalized sequence numbers.
        gateway_epoch, frames, incomplete = await self._read_gateway_replay(
            connection, session.runtime_id, current_epoch,
        )
        replay_epoch, events = normalize_gateway_replay(session_id, gateway_epoch, frames)
        result = {"sessionId": session_id, "source": "gateway", "epoch": replay_epoch}
        if epoch is None:
            if rows is not None:
                self._remember_compactions(session_id, (transcript_compaction(row) for row in rows
                                                       if row.get("row_kind") == "compaction"))
            seen = self._seen_compactions.setdefault(session_id, set())
            seen.update(payload["messageId"].removeprefix("sys-cmp-") for payload in compactions or [])
            snapshot = (merge_transcript_snapshot(session_id, rows or [], events, compactions=compactions)
                        if rows is not None or compactions else fold(events))
            max_messages = DEFAULT_WINDOW_MESSAGES if page_limit is None else page_limit
            max_turns = DEFAULT_WINDOW_TURNS if max_messages <= DEFAULT_WINDOW_MESSAGES else max_messages
            sliced = window_snapshot(
                snapshot,
                before_cursor=before_cursor,
                max_turns=max_turns,
                max_messages=max_messages,
            )
            if sliced is None:
                return {"sessionId": session_id, "source": "gateway", "code": "invalid_cursor",
                        "error": "Cursor not found"}
            windowed, has_more_before, next_cursor = sliced
            return {**result, "lastSeq": windowed.lastSeq, "snapshot": asdict(windowed),
                    "incomplete": incomplete or rows is None,
                    "hasMoreBefore": has_more_before, "beforeCursor": next_cursor}

        head = events[-1]["seq"] if events else 0
        if epoch != replay_epoch or last_seq > head:
            return {**result, "events": [], "hasMore": False, "snapshotRequired": True}
        pending = [event for event in events if event["seq"] > last_seq]
        response = {**result, "events": pending[:limit], "hasMore": len(pending) > limit}
        if incomplete and last_seq == 0:
            response["snapshotRequired"] = True
        return response

    async def _read_snapshot_transcript(self, stored_id: str) -> list[dict[str, Any]] | None:
        """Fetch raw rows for the epoch snapshot in gateway display order."""
        if self._managed_native is not None:
            try:
                async with asyncio.timeout(10):
                    return await self._managed_transcript(await self._online(), stored_id)
            except (*_TRANSPORT_ERRORS, JsonRpcError, ValueError):
                return None
        if self._canonical:
            rows: deque[dict[str, Any]] = deque()
            params = {"session_id": stored_id, "order": "latest", "limit": _HISTORY_LIMIT}
            cursors = set()
            try:
                async with asyncio.timeout(10):
                    connection = await self._online()
                    while True:
                        page = await connection.call("session.transcript", params)
                        batch = page.get("rows")
                        if (page.get("session_id", stored_id) != stored_id
                                or (cursors and page.get("reset"))
                                or not isinstance(batch, list)
                                or any(not isinstance(row, dict) for row in batch)):
                            raise ValueError("invalid Hermes transcript page")
                        rows.extendleft(reversed(batch))
                        cursor = page.get("next_cursor")
                        if not cursor:
                            return list(rows)
                        if not batch or not isinstance(cursor, str) or cursor in cursors:
                            raise ValueError("Hermes transcript cursor did not advance")
                        cursors.add(cursor)
                        params["cursor"] = cursor
            except (*_TRANSPORT_ERRORS, JsonRpcError, ValueError) as exc:
                _LOG.debug("Hermes snapshot transcript unavailable: %s", type(exc).__name__)
                return None

        headers = self._gateway_headers() if self.serve_url == self._http_base else {}
        if self._dashboard_token:
            headers["X-Hermes-Session-Token"] = self._dashboard_token
            headers.setdefault("Authorization", f"Bearer {self._dashboard_token}")
        url = f"{self._http_base}/api/sessions/{quote(stored_id, safe='')}/messages"
        rows: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                while True:
                    response = await client.get(url, headers=headers, params={
                        "limit": _HISTORY_LIMIT, "offset": len(rows), "order": "oldest",
                        "include_compacted": "true", "inline_images": "false",
                    })
                    response.raise_for_status()
                    data = response.json()
                    page = data.get("messages", data.get("data")) if isinstance(data, dict) else data
                    if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                        raise ValueError("invalid Hermes messages page")
                    pagination = data.get("pagination") if isinstance(data, dict) else None
                    page_limit = _HISTORY_LIMIT
                    if isinstance(pagination, dict):
                        if pagination.get("offset", len(rows)) != len(rows):
                            raise ValueError("Hermes messages offset did not advance")
                        page_limit = pagination.get("limit", page_limit)
                        if type(page_limit) is not int or page_limit <= 0:
                            raise ValueError("invalid Hermes messages page limit")
                    rows.extend(page)
                    if len(page) < page_limit:
                        return rows
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            _LOG.debug("Hermes snapshot transcript unavailable: %s", type(exc).__name__)
            return None

    @staticmethod
    async def _read_gateway_replay(
        connection: _GatewayConnection, runtime_id: str, epoch: str,
    ) -> tuple[str, list[dict[str, Any]], bool]:
        async def page_after(cursor: int) -> tuple[str, list[dict[str, Any]], int | None, bool, bool]:
            replay = await connection.call("session.events.since", {
                "session_id": runtime_id, "last_seen": cursor, "replay_epoch": epoch,
            })
            owner = replay.get("replay_epoch") or replay.get("epoch") or epoch
            page = replay["events"]
            head = replay.get("last_sequence", replay.get("latest_seq"))
            if not isinstance(owner, str) or not owner.strip():
                raise ValueError("Hermes replay has an invalid epoch")
            if not isinstance(page, list):
                raise ValueError("Hermes replay events must be an array")
            if head is not None and (type(head) is not int or not 0 <= head <= MAX_SESSION_SEQ):
                raise ValueError("Hermes replay has an invalid watermark")
            truncated = bool(replay.get("snapshot_required") or replay.get("truncated"))
            return owner, page, head, truncated, bool(replay.get("hasMore") or replay.get("has_more"))

        # The authority omits its entire retained suffix when the requested
        # cursor is too old. Find the oldest cursor it still accepts.
        async def retained_page(cursor: int, head: int) -> tuple[str, list[dict[str, Any]], bool]:
            low, high = cursor + 1, head - 1
            retained, more = [], False
            while low <= high:
                probe = (low + high) // 2
                owner, page, _, truncated, has_more = await page_after(probe)
                if owner != epoch:
                    return owner, [], False
                if truncated:
                    low = probe + 1
                else:
                    retained, more = page, has_more
                    high = probe - 1
            return epoch, retained, more

        for _ in range(2):
            frames = []
            cursor = 0
            incomplete = False
            while True:
                owner, page, head, truncated, has_more = await page_after(cursor)
                if owner == epoch and truncated and not page and head is not None:
                    owner, page, has_more = await retained_page(cursor, head)
                if owner != epoch:
                    epoch = owner
                    break
                incomplete |= truncated
                for frame in page:
                    if not isinstance(frame, dict):
                        raise ValueError("Hermes replay event must be an object")
                    if frame.get("session_id", runtime_id) != runtime_id:
                        raise ValueError("Hermes replay mixed sessions")
                    seq = frame["seq"]
                    if type(seq) is not int or not cursor < seq <= MAX_SESSION_SEQ:
                        raise ValueError("Hermes replay has an invalid event sequence")
                    incomplete |= seq != cursor + 1
                    cursor = seq
                    frames.append(frame)
                if not page or not has_more:
                    incomplete |= has_more or (head is not None and head != cursor)
                    return epoch, frames, incomplete
        return epoch, [], True

    @staticmethod
    async def _managed_transcript(connection: _GatewayConnection, stored_id: str) -> list[dict[str, Any]]:
        # This profile intentionally has no generic transcript RPC. Its resume
        # attaches an existing session only and neither refreshes hooks nor opens work.
        result = await connection.call("session.resume", {"session_id": stored_id, "omit_messages": False})
        rows = result.get("messages")
        if (result.get("session_id") != stored_id or result.get("stored_session_id") != stored_id
                or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)):
            raise ValueError("Invalid managed Hermes transcript")
        return rows

    async def _read_transcript(self, connection: _GatewayConnection, session: _Session,
                               limit: int = _HISTORY_LIMIT, *, attachment_reference: str | None = None) -> list[dict[str, Any]]:
        if self._managed_native is not None:
            if attachment_reference is not None:
                return []
            return _transcript_history(await self._managed_transcript(connection, session.stored_id))[-limit:]
        rows: deque[dict[str, Any]] = deque()
        history: list[dict[str, Any]] = []
        cursor: str | None = None
        seen = set()
        raw = attachment_reference is not None
        project = list if raw else _transcript_history
        try:
            while raw or len(history) < limit:
                params: dict[str, Any] = {"session_id": session.stored_id, "order": "latest", "limit": limit}
                if cursor:
                    params["cursor"] = cursor
                result = await connection.call("session.transcript", params, timeout=30)
                if raw and result.get("session_id", session.stored_id) != session.stored_id:
                    return []
                page = result.get("rows") or []
                if raw and not isinstance(page, list):
                    return []
                if result.get("reset") and cursor:
                    # A rotation invalidated the page being assembled. The fresh
                    # page replaces everything fetched under its previous cursor.
                    # Attachment checks fall back to rows with explicit session ownership.
                    return [] if raw else _transcript_history(page)[-limit:]
                rows.extendleft(reversed(page))
                history = project(list(rows))
                if raw and attachment_reference in transcript_attachment_paths(history, session.stored_id):
                    break
                next_cursor = result.get("next_cursor")
                if not page or not next_cursor or next_cursor in seen:
                    break
                seen.add(next_cursor)
                cursor = next_cursor
        except JsonRpcError as exc:
            if raw or self._canonical or exc.code != -32601:
                # A legacy fresh session may not have been persisted yet. Its history
                # comes from session.history when the transcript verb is unavailable.
                raise
            result = await connection.call("session.history", {"session_id": session.runtime_id})
            history = _transcript_history(result.get("messages") or [])
        return history if raw else history[-limit:]

    async def restore_attachment_writes(self, session_id: str, reference: str) -> set[str]:
        try:
            async with asyncio.timeout(5):
                connection = await self._online()
                # session.transcript reads a stored session without attaching to its runtime.
                rows = await self._read_transcript(connection, _Session(session_id), attachment_reference=reference)
        except (*_TRANSPORT_ERRORS, ConnectionError, JsonRpcError):
            return set()
        paths = transcript_attachment_paths(rows, session_id)
        if paths:
            self._attachment_writes.setdefault(session_id, set()).update(paths)
        return paths

    async def _recover(self, connection: _GatewayConnection, sid: str, session: _Session) -> None:
        turn = self._active.get(sid)
        session.held = []
        try:
            replay: dict[str, Any] = {}
            previous_runtime_id = session.runtime_id
            replay_params = {"session_id": session.runtime_id, "last_seen": session.seq}
            if self._canonical and session.epoch:
                # On the authority, this read before resume installs a per-client
                # cursor so the attach flushes events that arrived between the RPCs.
                replay_params["replay_epoch"] = session.epoch
                with suppress(JsonRpcError):
                    replay = await connection.call("session.events.since", replay_params)
            interactive = session.interactive_connection is not None
            snapshot = await self._resume(connection, sid, session, lazy=not interactive)
            if interactive:
                session.interactive_connection = connection
            if not self._canonical and session.epoch == self._epoch and previous_runtime_id == session.runtime_id:
                replay_params["session_id"] = session.runtime_id
                with suppress(JsonRpcError):
                    replay = await connection.call("session.events.since", replay_params)

            gap = not replay or bool(replay.get("truncated") or replay.get("snapshot_required"))
            if gap:
                session.epoch = snapshot.get("replay_epoch") or self._epoch
                session.seq = snapshot.get("last_sequence") or 0
            try:
                session.transcript = await self._read_transcript(connection, session)
            except JsonRpcError as exc:
                _LOG.debug("Hermes transcript resync failed: %s", exc.code)

            for event in replay.get("events") or []:
                self._deliver(sid, session, {"method": "event", "params": event})
            receipt = None
            legacy_lost = False
            if turn is not None:
                # Keep the live overlay when the server hasn't committed its latest
                # text. A terminal receipt repairs a gap without resubmitting the turn.
                if gap and self._canonical and turn.admission_id:
                    receipt = await connection.call("prompt.receipt", {
                        "session_id": session.runtime_id, "admission_id": turn.admission_id, "include_result": True,
                    })
                elif gap and not self._canonical and not snapshot.get("running"):
                    legacy_lost = True
                for prompt in snapshot.get("prompts") or []:
                    if prompt.get("kind") == "approval":
                        turn.events.put_nowait({"type": "approval.request", "payload": prompt})
                if not snapshot.get("open_requests") and (pending := snapshot.get("pending_approval")):
                    turn.events.put_nowait({"type": "approval.request", "payload": pending})
                for request in [*(replay.get("open_requests") or []), *(snapshot.get("open_requests") or [])]:
                    if request.get("method") == "approval" and request.get("id"):
                        turn.events.put_nowait({"type": "approval.request", "rpc_id": request["id"],
                                                "payload": request.get("params") or {}})
            for frame in session.held:
                self._deliver(sid, session, frame)
            if turn is not None and receipt is not None:
                self._recover_receipt(turn, receipt)
            elif turn is not None and legacy_lost:
                turn.events.put_nowait({"type": "_failed", "payload": {
                    "error": "Hermes 重连后无法确认断线期间的回合终态",
                }})
        except (JsonRpcError, ValueError, PermissionError) as exc:
            session.connection = None
            if self._runtime_sessions.get(session.runtime_id) == sid:
                self._runtime_sessions.pop(session.runtime_id)
            if turn is not None:
                turn.events.put_nowait({"type": "_failed", "payload": {"error": str(exc)}})
        finally:
            session.held = None

    @staticmethod
    def _recover_receipt(turn: _Turn, receipt: dict[str, Any]) -> None:
        if receipt.get("status") == "unknown":
            turn.events.put_nowait({"type": "_failed", "payload": {"error": "Hermes 回合状态未知"}})
        if receipt.get("status") == "terminal":
            result = receipt.get("result") or {}
            if not isinstance(result, dict):
                result = {}
            turn.events.put_nowait({"type": "message.complete", "admission_id": turn.admission_id, "payload": {
                "status": receipt.get("outcome"), "text": result.get("final_response") or result.get("text"),
                "error": result.get("error"), "turn_usage": receipt.get("usage"),
            }})

    async def list_sessions(self, *, page: int = 1, limit: int = 30) -> list[dict[str, Any]]:
        connection = await self._online()
        limit = min(100, max(1, limit))
        offset = (min(100, max(1, page)) - 1) * limit
        params: dict[str, Any] = {"limit": offset + limit}
        if self._canonical:
            params.update(picker=True, limit=min(offset + limit, 200))
            stored, live = await asyncio.gather(
                connection.call("session.list", {**params, "scope": "stored"}),
                connection.call("session.list", {**params, "scope": "live"}),
            )
            by_id = {row.get("session_id") or row.get("id"): row
                     for row in [*stored.get("sessions", []), *live.get("sessions", [])]}
            listing = sorted(by_id.values(), key=lambda row: row.get("last_active_at") or row.get("started_at") or 0,
                             reverse=True)
        else:
            listing = (await connection.call("session.list", params)).get("sessions", [])
        rows = [
            {**row, "sessionId": row.get("session_id") or row.get("id"),
             "updatedAt": row.get("last_active_at") or row.get("last_active") or row.get("started_at")}
            for row in listing
        ][offset:offset + limit]
        if self._managed_native is not None:
            managed_rows = []
            for row in rows:
                with suppress(PathOutsideAllowedRootsError):
                    managed_rows.append({**row, "cwd": str(self._managed_workspace(row.get("cwd")))})
            rows = managed_rows
        elif not self._canonical and any(not row.get("cwd") for row in rows):
            await self._enrich_legacy_list(rows, offset, limit)
        return self._session_summaries(rows)

    async def _enrich_legacy_list(self, rows: list[dict[str, Any]], offset: int, limit: int) -> None:
        """Standalone session.list omits cwd. Use the dashboard's read-only metadata API."""
        token = self._dashboard_token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                page = await client.get(f"{self._http_base}/api/sessions", headers=headers,
                                        params={"offset": offset, "limit": limit, "order": "recent"})
                page.raise_for_status()
            metadata = {row.get("id"): row for row in page.json().get("sessions") or []}
        except (httpx.HTTPError, ValueError):
            return
        for row in rows:
            if detail := metadata.get(row["sessionId"]):
                row.update({key: detail[key] for key in ("cwd", "model") if key in detail})
                # Legacy session.list only carries started_at, so a long-running session that was
                # active minutes ago sorts as if it were a day old and sinks out of the client's
                # preview list. Prefer the dashboard's authoritative last-active timestamp.
                last_active = detail.get("last_active") or detail.get("last_active_at") or detail.get("updated_at")
                if isinstance(last_active, (int, float)) and last_active > 0:
                    row["updatedAt"] = last_active

    async def open_session(self, *, cwd: str, session_id: str | None = None,
                           use_worktree: bool = False) -> dict[str, Any]:
        native = self._managed_native
        if native is not None and (use_worktree or ensure_allowed_path(cwd, self.allowed_roots) != self._managed_workspace(None)):
            raise ValueError("Hermes managed native is text-only and requires its configured workspace")
        connection = await self._online()
        seed = session_id or (f"hermes-{uuid4().hex}" if native is not None else f"hermes-{uuid4().hex[:8]}")
        path, worktree = prepare_session_dir(cwd, self.allowed_roots, session_id=seed, use_worktree=use_worktree)
        async with self._history_lock:
            if session_id:
                sid = session_id
                session = await self._session(connection, sid, lazy=False)
                if use_worktree and sid not in self._active and self._session_cwds[sid] != path:
                    if self._canonical:
                        await self._mutate(connection, session, "workspace", {"cwd": str(path)})
                    else:
                        await connection.call("session.cwd.set", {"session_id": session.runtime_id, "cwd": str(path)})
                    self._session_cwds[sid] = path
                path = self._require_cwd(sid)
            else:
                # Studiolo is a local desktop UI; "acp" was the old stdio adapter's label before the WS migration.
                params = {"cwd": str(native.profile_home if native else path),
                          "source": "gui" if self._canonical else "desktop"}
                params["request_id" if self._canonical else "idempotency_key"] = seed
                result = await connection.call("session.create", params, timeout=30)
                sid = result.get("stored_session_id") or result.get("session_id")
                if not isinstance(sid, str) or not sid:
                    raise ValueError("Hermes 未返回会话 ID")
                session = self._sessions.setdefault(sid, _Session(sid))
                self._session_cwds[sid] = path
                self._remember_snapshot(connection, sid, session, result)
                session.interactive_connection = connection
                session.epoch = result.get("replay_epoch") or self._epoch
                session.seq = result.get("last_sequence") or 0
        return {"sessionId": sid, "provider": self.provider, "cwd": str(path), "worktreePath": worktree,
                "title": session.info.get("title") or f"Hermes ({path.name})",
                **self.session_effort_fields(sid), **self.session_model_fields(sid)}

    async def get_history(self, *, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, _HISTORY_LIMIT))
        if session_id in self._active:
            return deepcopy(list(self._history.get(session_id, ()))[-limit:])
        connection = await self._online()
        async with self._history_lock:
            session = await self._session(connection, session_id)
            history = await self._read_transcript(connection, session, limit)
            session.transcript = history
            self._remember_compactions(session_id, history)
        return deepcopy(history[-limit:])

    async def list_models(self) -> list[dict[str, Any]]:
        connection = await self._online()
        result = await connection.call("model.options")
        efforts = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
        models = []
        for provider in result.get("providers") or []:
            slug = provider.get("slug") or ""
            capabilities = provider.get("capabilities") or {}
            for model in provider.get("models") or []:
                flags = capabilities.get(model) or {}
                models.append({
                    "id": f"{slug}:{model}" if slug else model, "label": model, "provider": slug,
                    "efforts": efforts if flags.get("reasoning", True) else [],
                })
        current = result.get("model")
        slug = result.get("provider") or ""
        if not models and current:
            models.append({"id": f"{slug}:{current}" if slug else current, "label": current,
                           "provider": slug, "efforts": efforts})
        self._picker_models = models
        return models

    async def _mutate(self, connection: _GatewayConnection, session: _Session, operation: str,
                      payload: dict[str, Any], *, timeout: float = 30) -> dict[str, Any]:
        # Fetch current revision/generation together. Mutations race other viewers
        # and must use the owner's fence instead of overwriting their changes.
        try:
            async with asyncio.timeout(_SESSION_RESUME_TIMEOUT):
                snapshot = await connection.call(
                    "session.resume", {"session_id": session.stored_id, "omit_messages": True},
                    timeout=_SESSION_RESUME_TIMEOUT,
                )
        except TimeoutError as exc:
            raise ResumeTimeoutError(
                f"Hermes session.resume timed out after {_SESSION_RESUME_TIMEOUT:g}s"
            ) from exc
        return await connection.call("session.mutate", {
            "session_id": snapshot["session_id"], "request_id": uuid4().hex, "operation": operation,
            "payload": payload, "expected_revision": snapshot["revision"],
            "expected_generation": snapshot["execution_generation"],
        }, timeout=timeout)

    async def _set_model(self, connection: _GatewayConnection, sid: str, session: _Session,
                         model_id: str) -> dict[str, Any]:
        if self._model_by_session.get(sid) == model_id:
            return self.session_model_fields(sid)
        slugs = {row["provider"] for row in self._picker_models or []}
        slugs.add(str(session.info.get("provider") or ""))
        provider = next((slug for slug in sorted(slugs, key=len, reverse=True)
                         if slug and model_id.startswith(slug + ":")), "")
        model = model_id[len(provider) + 1:] if provider else model_id
        if not provider and ":" in model_id:
            provider, _, model = model_id.partition(":")
        if self._canonical:
            result = await self._mutate(connection, session, "model", {
                "model": model, **({"provider": provider} if provider else {}),
            })
            info = await connection.call("session.info", {"session_id": session.runtime_id})
        else:
            command = quote_arg(model) + (f" --provider {quote_arg(provider)}" if provider else "")
            result = await connection.call("config.set", {
                "session_id": session.runtime_id, "key": "model", "value": command, "scope": "session",
            })
            info = (await connection.call("session.activate", {
                "session_id": session.runtime_id, "omit_messages": True,
            })).get("info") or {}
        if result.get("status") in ("confirm_required", "selection_required", "refused") or result.get("confirm_required"):
            raise ValueError(str(result.get("message") or "Hermes 需要确认模型切换"))
        self._context_usage.pop(sid, None)
        self._effort_by_session.pop(sid, None)
        self._remember_info(sid, session, info)
        fields = self.session_model_fields(sid)
        if not fields:
            raise ValueError("Hermes 未返回当前会话模型")
        return fields

    async def set_session_model(self, *, session_id: str, model_id: str) -> dict[str, Any] | None:
        connection = await self._online()
        async with self._history_lock:
            if session_id in self._active:
                raise ValueError("当前会话已有任务运行中")
            session = await self._session(connection, session_id)
            return await self._set_model(connection, session_id, session, model_id)

    async def _set_effort(self, connection: _GatewayConnection, sid: str, session: _Session,
                          effort: str) -> dict[str, Any]:
        if self._canonical:
            await self._mutate(connection, session, "reasoning", {"effort": None if effort == "default" else effort})
            info = await connection.call("session.info", {"session_id": session.runtime_id})
        else:
            if effort == "default":
                profile = await connection.call("config.get", {"key": "reasoning"})
                effort = profile["value"]
            result = await connection.call("config.set", {
                "session_id": session.runtime_id, "key": "reasoning", "value": effort, "scope": "session",
            })
            info = {"reasoning_effort": result.get("value")}
        self._remember_info(sid, session, info)
        fields = self.session_effort_fields(sid)
        if not fields:
            raise ValueError("Hermes 未返回当前思考强度")
        return fields

    async def set_session_effort(self, *, session_id: str, effort: str) -> dict[str, Any]:
        connection = await self._online()
        async with self._history_lock:
            if session_id in self._active:
                raise ValueError("当前会话已有任务运行中")
            session = await self._session(connection, session_id)
            return await self._set_effort(connection, session_id, session, effort)

    async def _usage(self, connection: _GatewayConnection, session: _Session) -> dict[str, Any]:
        if not self._canonical:
            return await connection.call("session.usage", {"session_id": session.runtime_id}, timeout=5)
        params = {"session_id": session.runtime_id}
        stats = await connection.call("session.stats", params, timeout=5)
        # resume 之后 stats 的 context_tokens 会归零，真实占用只在 context_breakdown 里
        if not safe_token_int(stats.get("context_tokens")):
            with suppress(JsonRpcError, TimeoutError):
                breakdown = await connection.call("session.context_breakdown", params, timeout=5)
                used = safe_token_int(breakdown.get("estimated_total")) or sum(
                    safe_token_int(row.get("tokens")) for row in breakdown.get("categories") or []
                    if isinstance(row, dict)
                )
                if used:
                    return {**stats, "context_tokens": used,
                            "context_length": breakdown.get("context_max") or stats.get("context_length")}
        return stats

    @staticmethod
    def _context(usage: dict[str, Any]) -> dict[str, Any] | None:
        if "context_tokens" in usage and "context_used" not in usage:
            usage = {**usage, "context_used": usage["context_tokens"], "context_max": usage.get("context_length"),
                     "context_estimated": usage.get("context_source") not in (None, "provider_usage")}
        return _hermes_context(usage)

    async def get_context_usage(self, *, session_id: str) -> dict[str, Any] | None:
        connection = await self._online()
        async with self._history_lock:
            session = await self._session(connection, session_id)
        params = {"session_id": session.runtime_id}
        usage = None
        with suppress(JsonRpcError, TimeoutError):
            usage = self._context(await self._usage(connection, session))
        if not usage or not usage.get("capacityTokens"):
            with suppress(JsonRpcError, TimeoutError):
                usage = self._context(await connection.call("session.context_breakdown", params, timeout=2)) or usage
        return usage or self._context_usage.get(session_id)

    async def rename_session(self, *, session_id: str, title: str) -> dict[str, Any]:
        connection = await self._online()
        async with self._history_lock:
            session = await self._session(connection, session_id)
            if self._canonical:
                result = await self._mutate(connection, session, "rename", {"title": title})
            else:
                result = await connection.call("session.title", {"session_id": session.runtime_id, "title": title})
            session.info["title"] = result.get("title") or title
        return {"sessionId": session_id, "title": session.info["title"]}

    async def delete_session(self, *, session_id: str) -> None:
        connection = await self._online()
        async with self._history_lock:
            if session_id in self._active:
                raise ValueError("当前会话已有任务运行中")
            session = await self._session(connection, session_id)
            if self._canonical:
                await self._mutate(connection, session, "delete", {})
            else:
                snapshot = await connection.call("session.activate", {"session_id": session.runtime_id,
                                                                     "omit_messages": True})
                if snapshot.get("running"):
                    raise ValueError("Hermes 会话仍有运行中的回合")
                await connection.call("session.close", {"session_id": session.runtime_id})
                session.connection = None
                await connection.call("session.delete", {"session_id": session.stored_id})
            self._runtime_sessions.pop(session.runtime_id, None)
            for cache in (self._sessions, self._session_cwds, self._history, self._attachment_writes, self._context_usage,
                          self._seen_compactions,
                          self._model_by_session, self._effort_current):
                cache.pop(session_id, None)
            self._resume_cache.pop((session_id, True), None)
            self._resume_cache.pop((session_id, False), None)

    async def compact_session(self, *, session_id: str) -> dict[str, Any]:
        connection = await self._online()
        async with self._history_lock:
            if session_id in self._active:
                raise ValueError("当前会话已有任务运行中")
            session = await self._session(connection, session_id)
            if self._canonical:
                # 压缩前先取一次用量，卡片才能显示「x → y tokens」
                with suppress(JsonRpcError, TimeoutError, _TRANSPORT_ERRORS):
                    before = self._context(await self._usage(connection, session))
                    if before:
                        self._context_usage[session_id] = before
                result = await self._mutate(connection, session, "compress", {}, timeout=600)
                target = result.get("target_session_id")
                if isinstance(target, str) and target:
                    # 压缩可能把会话拆到新 id，后续取证要跟过去
                    session.stored_id = target
                # 原地压缩也会在 transcript 里留下 row_kind=compaction，统一单次取证
                card = await self.compaction_from_transcript(session_id)
                if card is not None:
                    with suppress(JsonRpcError, TimeoutError, _TRANSPORT_ERRORS):
                        after = self._context(await self._usage(connection, session))
                        if after and type(after.get("usedTokens")) is int:
                            card["systemEvent"]["detail"]["afterTokens"] = after["usedTokens"]
                    return card
                return {"supported": True}
            result = await connection.call("session.compress", {"session_id": session.runtime_id}, timeout=600)
            if not result.get("compressed") and result.get("status") != "compressed":
                return {"supported": True}
            compacted = await self.compaction_from_transcript(session_id)
            counts = {target: result[source] for source, target in
                      (("before_tokens", "beforeTokens"), ("after_tokens", "afterTokens"))
                      if type(result.get(source)) is int and result[source] >= 0}
            if counts:
                compacted = compacted or compaction_frame(compaction_record(uuid4().hex))
                compacted["systemEvent"]["detail"].update(counts)
            return compacted or {"supported": True}

    def _remember_compactions(self, sid: str, history: Iterable[dict[str, Any]]) -> None:
        self._seen_compactions.setdefault(sid, set()).update(
            row["id"].removeprefix("sys-cmp-") for row in history if row.get("systemEvents")
        )

    async def compaction_from_transcript(self, sid: str) -> dict[str, Any] | None:
        session = self._sessions.get(sid)
        connection = self._connection
        if session is None or connection is None:
            return None
        before = self._context_usage.get(sid, {})
        params = {"session_id": session.stored_id, "order": "latest", "limit": 8}
        # The authority always includes compacted display rows and rejects extra RPC fields.
        if not self._canonical:
            params["include_compacted"] = "true"
        try:
            result = await connection.call("session.transcript", params, timeout=5)
        except JsonRpcError as exc:
            if getattr(exc, "code", None) == -32601:
                self._transcript_available = False
            return None
        except _TRANSPORT_ERRORS:
            return None
        seen = self._seen_compactions.setdefault(sid, set())
        rows = [row for row in result.get("rows") or []
                if isinstance(row, dict) and row.get("row_kind") == "compaction" and row.get("row_id") is not None]
        latest = next((row for row in reversed(rows) if str(row["row_id"]) not in seen), None)
        seen.update(str(row["row_id"]) for row in rows)
        if latest is None:
            return None
        boundary = transcript_compaction(latest)
        detail = boundary["systemEvents"][0]["detail"]
        if "usedTokens" in before:
            detail["beforeTokens"] = before["usedTokens"]
        if before.get("capacityTokens"):
            detail["capacityTokens"] = before["capacityTokens"]
        if sid in self._active:
            self._history[sid].append(boundary)
        return compaction_frame(boundary)

    async def send_prompt(
        self,
        *,
        session_id: str,
        text: str,
        request_id: str,
        emit: EventEmitter,
        request_approval: ApprovalCallback,
        attachments: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        native = self._managed_native is not None
        if native and (attachments or options or not 0 < len(text) <= 32768 or text.lstrip().startswith("/")):
            raise ValueError("Hermes managed native accepts only plain text without runtime options or attachments")
        sid = session_id
        connection = await self._online()
        turn = _Turn(request_id, emit, request_approval)
        async with self._history_lock:
            if sid in self._active:
                raise ValueError("当前会话已有任务运行中")
            session = await self._session(connection, sid, lazy=False)
            if not self._canonical:
                snapshot = await connection.call("session.activate", {"session_id": session.runtime_id,
                                                                     "omit_messages": True})
                self._remember_snapshot(connection, sid, session, snapshot)
                if snapshot.get("running"):
                    raise ValueError("当前会话已有任务运行中")
            if (options or {}).get("model"):
                await self._set_model(connection, sid, session, str(options["model"]))
            if (effort := str((options or {}).get("effort") or "").strip().lower()) and (
                    effort != self._effort_by_session.get(sid)):
                await self._set_effort(connection, sid, session, effort)
                self._effort_by_session[sid] = effort
            with suppress(JsonRpcError, TimeoutError):
                turn.baseline = _usage_counts(await self._usage(connection, session))
            with suppress(JsonRpcError, TimeoutError):
                session.transcript = await self._read_transcript(connection, session)
                self._remember_compactions(sid, session.transcript)
            messages = deque(session.transcript, maxlen=_HISTORY_LIMIT)
            self._active[sid] = turn
            self._turns[sid] = (request_id, emit)
            self._save_history(sid, messages)
            messages.append({"role": "user", "text": text, "runId": request_id})
        try:
            await self._emit_turn(sid, turn, {"type": "Accepted", "provider": self.provider,
                                              **self.session_effort_fields(sid), **self.session_model_fields(sid)})
            canonical = self._canonical
            params = {"session_id": session.runtime_id, "text": merge_prompt_with_attachments(text, attachments)}
            if canonical:
                params["submission_id"] = request_id
                if native:
                    params["finite"] = True  # Keep the actual final model result in the durable authority receipt.
            else:
                # Another viewer may start a turn after activate. Never redirect
                # that viewer's active generation as a side effect of send.
                params["queued"] = True
            try:
                receipt = await connection.call("prompt.submit", params)
            except (ConnectionError, TimeoutError):
                if not canonical:
                    raise ConnectionError("Hermes 连接中断，无法确认是否接收了消息") from None
                # The owner keys admissions on submission_id, so an ambiguous
                # delivery can be looked up by retrying the exact same input.
                connection = await self._online(timeout=30)
                if not self._canonical or session.connection is not connection:
                    raise ConnectionError("Hermes 重连后无法确认是否接收了消息") from None
                receipt = await connection.call("prompt.submit", {**params, "session_id": session.runtime_id})
            turn.admission_id = str(receipt.get("admission_id") or "")
            turn.generation = receipt.get("execution_generation")
            turn.legacy_queued = not canonical and receipt.get("status") == "queued"
            turn.admitted.set()
            if receipt.get("voice_stopped") or receipt.get("status") == "stopped":
                await self._emit_turn(sid, turn, {"type": "Completed"})
                return
            if canonical and not turn.admission_id:
                raise RuntimeError("Hermes 未返回回合接收回执")
            if canonical and receipt.get("status") in ("unknown", "terminal"):
                receipt = await connection.call("prompt.receipt", {
                    "session_id": session.runtime_id, "admission_id": turn.admission_id, "include_result": True,
                })
                self._recover_receipt(turn, receipt)

            while not await self._handle_event(sid, session, turn, await turn.events.get()):
                pass
        finally:
            self._remember_attachment_writes(sid, request_id)
            self._active.pop(sid, None)
            self._turns.pop(sid, None)
            turn.admitted.set()
            for task in turn.approval_tasks.values():
                task.cancel()
            await asyncio.gather(*turn.approval_tasks.values(), return_exceptions=True)

    @staticmethod
    async def _emit_turn(sid: str, turn: _Turn, event: dict[str, Any]) -> None:
        await turn.emit({**event, "sessionId": sid, "runId": turn.request_id, "requestId": turn.request_id})

    async def steer(self, *, session_id: str, text: str) -> bool:
        if not (turn := self._active.get(session_id)) or not text.strip():
            return False
        await turn.admitted.wait()
        connection = await self._online()
        if self._active.get(session_id) is not turn:
            return False
        session = self._sessions[session_id]
        if session.connection is not connection or turn.legacy_queued:
            return False
        params = {"session_id": session.runtime_id, "text": text}
        if self._canonical:
            if turn.generation is None:
                return False
            params["execution_generation"] = turn.generation
        try:
            result = await connection.call("session.steer", params)
        except JsonRpcError as exc:
            if exc.code == 4010 or exc.message in _STEER_REFUSALS:
                return False
            raise
        return result.get("status") == "queued"

    async def steer_external(self, *, session_id: str, text: str) -> bool:
        if not text.strip():
            return False
        state = await self._session_running_state(session_id, require_runtime=True)
        if state is None or not state.running or not state.runtime_id or state.connection is None or not state.cwd:
            return False
        try:
            ensure_allowed_path(state.cwd, self.allowed_roots)
        except PathOutsideAllowedRootsError:
            return False
        params: dict[str, Any] = {"session_id": state.runtime_id, "text": text}
        if self._canonical and state.execution_generation is not None:
            params["execution_generation"] = state.execution_generation
        # Use the same gateway connection that resumed the runtime session.
        try:
            result = await state.connection.call("session.steer", params)
        except JsonRpcError as exc:
            if exc.code in (4001, 4010) or exc.message in _STEER_REFUSALS:
                return False
            raise
        return result.get("status") == "queued"

    async def cancel(self, *, session_id: str, run_id: str | None = None, request_id: str | None = None) -> None:
        turn = self._active.get(session_id)
        if turn is None or any(value and value != turn.request_id for value in (run_id, request_id)):
            return
        await turn.admitted.wait()
        connection = await self._online()
        if self._active.get(session_id) is not turn:
            return
        session = self._sessions[session_id]
        if session.connection is not connection:
            raise ConnectionError("Hermes 会话尚未恢复")
        if turn.legacy_queued:
            raise ValueError("当前 Hermes 连接无法单独取消排队中的回合")
        params = {"session_id": session.runtime_id}
        if self._canonical and turn.generation is None:
            receipt = await connection.call("prompt.cancel", {**params, "admission_id": turn.admission_id})
            self._recover_receipt(turn, receipt)
        else:
            if self._canonical:
                params["execution_generation"] = turn.generation
            await connection.call("session.interrupt", params)

    async def _handle_event(self, sid: str, session: _Session, turn: _Turn, frame: dict[str, Any]) -> bool:
        kind = frame.get("type")
        payload = frame.get("payload") or {}
        if kind == "session.info":
            self._remember_info(sid, session, payload)
            await self._emit_context(sid, turn, payload.get("usage") or {}, metadata=True)
            return False
        if turn.legacy_queued and kind != "_failed":
            if kind != "message.start":
                return False
            turn.legacy_queued = False
        admission_id = frame.get("admission_id") or payload.get("admission_id")
        generation = frame.get("execution_generation", payload.get("execution_generation"))
        if admission_id and admission_id != turn.admission_id:
            return False
        if self._canonical:
            if admission_id and generation is not None:
                turn.generation = generation
            if generation is not None and generation != turn.generation:
                return False
            if turn.generation is None and not admission_id and kind != "_failed":
                return False

        if kind in ("message.delta", "message.token"):
            if text := payload.get("text"):
                await self._append_reply(sid, turn, payload, text)
        elif kind in ("reasoning.delta", "thinking.delta") or (kind == "reasoning.available" and not turn.thought):
            await self._append_delta(sid, turn, payload.get("text"), thought=True)
        elif kind == "message.interim":
            if isinstance(text := payload.get("text"), str) and not payload.get("already_streamed") and text != turn.reply_tail:
                await self._append_delta(sid, turn, text)
            turn.reply_tail = ""
        elif kind in ("tool.start", "tool.progress", "tool.complete"):
            await self._emit_tool(sid, turn, kind, payload)
            if kind == "tool.complete" and isinstance(payload.get("todos"), list):
                await self._emit_turn(sid, turn, build_todo_updated_event(session_id=sid, items=payload["todos"]))
        elif kind == "todo.updated" and isinstance(payload.get("todos"), list):
            await self._emit_turn(sid, turn, build_todo_updated_event(session_id=sid, items=payload["todos"]))
        elif kind == "session.usage":
            if isinstance(payload.get("usage"), dict):
                payload = {**payload, **payload["usage"]}
            session.info["usage"] = payload
            await self._emit_context(sid, turn, payload)
        elif kind == "status.update":
            status = payload.get("kind")
            text = payload.get("text")
            if status in ("compacting", "compressing"):
                await self._emit_turn(sid, turn, {"type": "SessionCompacting", "supported": True})
            elif status == "compacted":
                if compacted := await self.compaction_from_transcript(sid):
                    turn.compaction_card_sent = True
                    await self._emit_turn(sid, turn, compacted)
                elif turn.compaction_card_sent or self._transcript_available:
                    await self._emit_turn(sid, turn, {"type": "SessionCompacting", "active": False})
                else:
                    # legacy 网关没有 session.transcript，拿不到权威压缩行；
                    # 用回合 id 兜底成一张无摘要卡片（进事件日志，刷新仍在），
                    # 避免"压缩了但界面什么都不显示"。
                    before = self._context_usage.get(sid) or {}
                    detail: dict[str, Any] = {}
                    if type(before.get("usedTokens")) is int:
                        detail["beforeTokens"] = before["usedTokens"]
                    if type(before.get("capacityTokens")) is int:
                        detail["capacityTokens"] = before["capacityTokens"]
                    await self._emit_turn(sid, turn, {
                        "type": "SessionCompacted",
                        "supported": True,
                        "messageId": f"sys-cmp-turn-{turn.request_id}",
                        "systemEvent": {
                            "kind": "compacted",
                            "at": int(time() * 1000),
                            "detail": {**detail, "fallback": True},
                        },
                    })
                    turn.compaction_card_sent = True
            elif status == "warn" and isinstance(text, str) and "compact" in text.lower():
                await self._emit_turn(sid, turn, {"type": "SessionCompacting", "active": False})
                await self._emit_turn(sid, turn, {"type": "Notice", "level": "error", "text": text})
        elif kind == "approval.request":
            self._start_approval(sid, session, turn, payload, frame.get("rpc_id"))
        elif kind in ("approval.settled", "request.cancel"):
            key = str(payload.get("prompt_id") or payload.get("id") or "")
            if task := turn.approval_tasks.get(key):
                task.cancel()
        elif kind in ("message.complete", "_failed"):
            await self._finish_turn(sid, session, turn, payload, failed=kind == "_failed")
            return True
        return False

    async def _append_delta(self, sid: str, turn: _Turn, text: Any, *, thought: bool = False) -> None:
        if not isinstance(text, str) or not text:
            return
        if thought:
            turn.thought += text
        else:
            turn.text += text
            turn.reply_tail += text
        self._record_history_update(self._history[sid], "agent_thought_chunk" if thought else "agent_message_chunk",
                                    text, None, turn.request_id)
        await self._emit_turn(sid, turn, {"type": "ThoughtDelta" if thought else "TextDelta", "text": text})

    async def _append_reply(self, sid: str, turn: _Turn, payload: dict[str, Any], text: str) -> None:
        turn_id, segment, offset = (payload.get(key) for key in ("turn_id", "segment", "offset"))
        if isinstance(turn_id, str) and isinstance(segment, int) and isinstance(offset, int):
            key = (turn_id, segment)
            encoded = text.encode("utf-16-le")
            previous = turn.reply_offsets.get(key, 0)
            if previous and offset < previous:
                text = encoded[(previous - offset) * 2:].decode("utf-16-le", errors="ignore")
            if key not in turn.reply_offsets and turn.reply_offsets:
                turn.reply_tail = ""
            turn.reply_offsets[key] = max(previous, offset + len(encoded) // 2)
        await self._append_delta(sid, turn, text)

    async def _emit_tool(self, sid: str, turn: _Turn, kind: str, payload: dict[str, Any]) -> None:
        if not (call_id := payload.get("tool_id")):
            return
        name = payload.get("name")
        result = payload.get("result")
        error = payload.get("error") or (result.get("error") if isinstance(result, dict) else None)
        status = ("error" if error else "completed") if kind == "tool.complete" else "running"
        duration = payload.get("duration_s")
        duration_ms = int(duration * 1000) if isinstance(duration, (int, float)) else None
        title = payload.get("context")
        output = _tool_output(payload.get("result_text") or result or payload.get("summary"))
        params = dict(session_id=sid, call_id=str(call_id), name=name, title=title, status=status,
                      tool_input=payload.get("args"), output=output, duration_ms=duration_ms,
                      error=_tool_output(error) if error else None)
        update = build_tool_call_update(**params, delta_output=payload.get("message") if kind == "tool.progress" else None)
        if kind == "tool.complete" and name in (None, "terminal"):
            if process_id := started_background_process(result, output):
                update["processId"] = process_id
        self._record_history_update(self._history[sid], "tool_call" if kind == "tool.start" else "tool_call_update",
                                    None, {key: value for key, value in update.items()
                                           if key not in ("type", "sessionId", "deltaOutput")}, turn.request_id)
        if kind == "tool.start":
            turn.reply_tail = ""
            await self._emit_turn(sid, turn, {"type": "ToolCall", "callId": str(call_id),
                                              "name": name or "tool", "title": title, "toolKind": None})
        await self._emit_turn(sid, turn, update)

    async def _emit_context(self, sid: str, turn: _Turn, usage: dict[str, Any], *, metadata: bool = False) -> None:
        context = self._context(usage)
        if not metadata and (context is None or context == self._context_usage.get(sid)):
            return
        if context is not None:
            self._context_usage[sid] = context
        fields = {**self.session_effort_fields(sid), **self.session_model_fields(sid)}
        if context or fields:
            await self._emit_turn(sid, turn, {"type": "ContextUsage",
                                              **({"contextUsage": context} if context else {}), **fields})

    def _start_approval(self, sid: str, session: _Session, turn: _Turn,
                        payload: dict[str, Any], rpc_id: Any) -> None:
        key = str(rpc_id or payload.get("prompt_id") or payload.get("request_id") or "")
        if key and (key not in turn.approval_tasks or turn.approval_tasks[key].done()):
            turn.approval_tasks[key] = asyncio.create_task(self._answer_approval(sid, session, turn, key, payload, rpc_id))

    async def _answer_approval(self, sid: str, session: _Session, turn: _Turn, key: str,
                               payload: dict[str, Any], rpc_id: Any) -> None:
        try:
            if key not in turn.approvals:
                timeout = payload.get("timeout_s")
                timeout = min(300, timeout) if isinstance(timeout, (int, float)) and timeout > 0 else 300
                command = str(payload.get("command") or payload.get("description") or "tool action")
                try:
                    async with asyncio.timeout(timeout):
                        decision = await turn.approve(sid, key, command, "medium")
                except TimeoutError:
                    decision = "deny"
                choices = payload.get("choices") or ["once", "session", "deny"]
                choice = "session" if decision == "allow_session" and "session" in choices else (
                    "once" if decision in ("allow_once", "allow_session") and "once" in choices else "deny")
                turn.approvals[key] = choice
            choice = turn.approvals[key]
            connection = await self._online(timeout=30)
            if self._active.get(sid) is not turn or session.connection is not connection:
                return
            if rpc_id is not None:
                await connection.write({"id": rpc_id, "result": {"choice": choice}})
            elif prompt_id := payload.get("prompt_id"):
                await connection.call("approval.respond", {"session_id": session.runtime_id, "prompt_id": prompt_id,
                                                           "execution_generation": payload.get("execution_generation"),
                                                           "choice": choice})
            else:
                await connection.call("approval.respond", {"session_id": session.runtime_id,
                                                           "request_id": payload.get("request_id"), "choice": choice})
        except (JsonRpcError, *_TRANSPORT_ERRORS) as exc:
            _LOG.debug("Hermes approval reply did not settle on this socket: %s", type(exc).__name__)
        except Exception:
            _LOG.exception("Hermes approval callback failed")

    async def _finish_turn(self, sid: str, session: _Session, turn: _Turn,
                           payload: dict[str, Any], *, failed: bool) -> None:
        status = payload.get("status") or payload.get("outcome")
        cancelled = status in ("cancelled", "canceled", "interrupted")
        if cancelled or failed or status in ("error", "failed", "unknown"):
            message = "已中断当前 Hermes 任务" if cancelled else str(
                payload.get("error") or payload.get("warning") or payload.get("text") or "Hermes 回合失败")
            terminal = {"type": "Failed", "code": "cancelled" if cancelled else "node_execution_error", "message": message}
        else:
            terminal = {"type": "Completed"}

        if not turn.thought:
            await self._append_delta(sid, turn, payload.get("reasoning"), thought=True)
        if (terminal["type"] == "Completed" or payload.get("partial") or cancelled) and not (
                payload.get("response_reused") or payload.get("response_previewed")):
            final = payload.get("text")
            if isinstance(final, str) and final and not turn.text.endswith(final):
                if final.startswith(turn.text):
                    await self._append_delta(sid, turn, final[len(turn.text):])
                elif final.startswith(turn.reply_tail):
                    await self._append_delta(sid, turn, final[len(turn.reply_tail):])
        usage = payload.get("usage") or {}
        await self._emit_context(sid, turn, usage)
        counts = _usage_counts(payload["turn_usage"]) if payload.get("turn_usage") else None
        if counts is None and turn.baseline is not None and usage:
            last = session.info.get("usage") or {}
            merged = {**usage}
            if last.get("total") == usage.get("total"):
                merged.update({key: last[key] for key in ("cache_read_tokens", "cache_read") if key in last})
            totals = _usage_counts(merged)
            if totals["totalTokens"] >= turn.baseline["totalTokens"]:
                counts = {key: max(0, value - turn.baseline[key]) for key, value in totals.items()}
        if counts and any(counts.values()):
            await self._emit_turn(sid, turn, build_token_usage_event(
                session_id=sid, run_id=turn.request_id, request_id=turn.request_id, scope="turn",
                input_tokens=counts["inputTokens"], cached_input_tokens=counts["cachedInputTokens"],
                output_tokens=counts["outputTokens"], reasoning_tokens=counts["reasoningTokens"],
                total_tokens=counts["totalTokens"], source="exact",
            ))
        await self._emit_turn(sid, turn, terminal)
