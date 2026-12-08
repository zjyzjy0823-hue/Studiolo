"""Only Core's one-shot, current lease claim authorizes a managed terminal action."""
import asyncio
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
import sqlite3
from time import monotonic
from typing import Any
from uuid import UUID
from weakref import WeakValueDictionary

import httpx

from .config import NodeConfig, PathOutsideAllowedRootsError, ensure_allowed_path
from .orch import OrchDispatcher
from .session_events import EventStore, SessionEventLog
from .terminal_session import TerminalEmitFn, TerminalManager


CONTROL_V1 = "workspace.control.v1"
ATTACH_V1 = "workspace.terminal.attach.v1"
PRIVATE_OUTPUT_V1 = "workspace.terminal.private-output.v1"
BINDING = frozenset({"operationId", "checkoutId", "devWorkspaceId", "workspaceGeneration",
                     "workspaceRepoKey", "worktreeId", "provider", "sessionId"})
_ACTIONS = frozenset({"attach", "open", "resize", "input", "signal", "close"})


def _uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class WorkspaceTerminalControl:
    def __init__(
        self, config: NodeConfig, manager: TerminalManager, orch: OrchDispatcher,
        log: Callable[[], SessionEventLog | None], emit: TerminalEmitFn,
    ):
        self.config, self.manager, self.orch, self.log, self.emit = config, manager, orch, log, emit
        self.connection: tuple[Any, str, str] | None = None
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.transport: httpx.AsyncBaseTransport | None = None

    def connect(self, websocket: Any, node_id: object, connection_id: object, server_capabilities: object = None) -> None:
        private_output = isinstance(server_capabilities, list) and PRIVATE_OUTPUT_V1 in server_capabilities
        self.connection = (websocket, node_id, connection_id) if private_output and _uuid(node_id) and _uuid(connection_id) else None

    def disconnect(self, websocket: Any) -> None:
        if self.connection is not None and self.connection[0] is websocket:
            self.connection = None

    async def _send_event(self, binding, epoch, event) -> None:
        # Terminal survives a transport change while the Node process survives.
        # Output during the gap is not replayed in this slice.
        conn, log = self.connection, self.log()
        if conn is None or log is None:
            return
        try:
            current_epoch = await asyncio.to_thread(log.store.current_epoch)
        except (OSError, sqlite3.Error):
            return
        if epoch == current_epoch and self.connection is conn:
            await self.emit({**event, "provider": binding["provider"], "devWorkspaceId": binding["devWorkspaceId"],
                             "dispatchId": binding["operationId"], "workspaceGeneration": binding["workspaceGeneration"],
                             "checkoutId": binding["checkoutId"], "nodeEpoch": epoch})

    def _local_binding(self, binding: dict, node_id: str) -> tuple[Path, Path, str] | None:
        receipt = self.orch.registered_receipt(binding, node_id)
        log = self.log()
        if receipt is None or log is None or not log.store.path.is_file():
            return None
        raw_worktree, raw_cwd = receipt.get("worktreePath"), receipt.get("cwd")
        if not isinstance(raw_worktree, str) or not isinstance(raw_cwd, str):
            return None
        path = ensure_allowed_path(raw_worktree, self.config.allowed_roots)
        cwd = ensure_allowed_path(raw_cwd, self.config.allowed_roots)
        if (path != Path(raw_worktree) or cwd != Path(raw_cwd) or not cwd.is_relative_to(path)
                or not cwd.is_dir() or not (path / ".git").is_file()
                or path.parent.name.casefold() != "studiolo-orch"):
            return None
        with EventStore(log.store.path, read_only=True) as store:
            epoch = store.current_epoch()
            origin = store.orch_session_origin(binding["sessionId"], binding["provider"])
        return (path, cwd, epoch) if origin == binding["operationId"] and epoch else None

    async def _claim(self, action_id: str, connection_id: str, epoch: str) -> int | None:
        async with httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=3.0) as client:
            response = await client.post(
                f"{self.config.core_url.rstrip('/')}/api/v1/fleet/dev/internal/terminal-permits/{action_id}/claim",
                headers={"Authorization": f"Bearer {self.config.node_token}"},
                json={"connectionId": connection_id, "nodeEpoch": epoch},
            )
            response.raise_for_status()
            grant = response.json()
            if not isinstance(grant, dict):
                return None
            ttl = grant.get("maxEffectMs")
            return ttl if grant.get("admitted") is True and type(ttl) is int and 0 < ttl <= 1000 else None

    async def handle(self, ws, frame: dict, node_id: str | None) -> dict:
        conn, binding = self.connection, frame.get("binding")
        if (conn is None or conn[0] is not ws or conn[1] != node_id or conn[2] != frame.get("connectionId")):
            return {"ok": False, "code": "workspace_control_connection_changed"}
        if (not isinstance(binding, dict) or binding.keys() != BINDING
                or not all(_uuid(binding[k]) for k in ("operationId", "devWorkspaceId", "checkoutId"))):
            return {"ok": False, "code": "workspace_control_action_denied"}

        def denied(code="workspace_control_action_denied"):
            return {"ok": False, "code": code}

        workspace = binding["devWorkspaceId"]
        lock = self._locks.setdefault(workspace, asyncio.Lock())
        async with lock:
            try:
                local = await asyncio.to_thread(self._local_binding, binding, conn[1])
                if local is None:
                    return denied()
                if self.connection is not conn:
                    return denied("workspace_control_connection_changed")
                _, cwd, epoch = local
                if frame.get("type") == "workspace.control.probe":
                    return {"ok": True, "binding": binding, "nodeEpoch": epoch}
                action_id, action = frame.get("actionId"), frame.get("terminal")
                if not _uuid(action_id) or not isinstance(action, dict) or not isinstance(action.get("action"), str) or action["action"] not in _ACTIONS:
                    return denied()
                if frame.get("nodeEpoch") != epoch:
                    return denied("workspace_control_epoch_changed")
                when = monotonic()
                lifetime = await self._claim(action_id, conn[2], epoch)
                if lifetime is None:
                    return denied()
                # Recheck after the RPC, including when a path or local epoch has
                # changed while waiting for Core. An admitted write is never replayed.
                fresh = await asyncio.to_thread(self._local_binding, binding, conn[1])
                if self.connection is not conn:
                    return denied("workspace_control_connection_changed")
                if fresh != local:
                    return denied("workspace_control_epoch_changed")
                if monotonic() - when >= lifetime / 1000:
                    return denied()
                result = asyncio.create_task(self._effect(binding, cwd, action, epoch))
                try:
                    return await asyncio.shield(result)
                except asyncio.CancelledError:
                    # Keep workspace serialization until a previously admitted
                    # write has finished, even if its transport disappears.
                    with suppress(Exception):
                        await result
                    raise
            except (PathOutsideAllowedRootsError, sqlite3.Error, ValueError, OSError, httpx.HTTPError):
                return denied()

    async def _effect(self, binding, cwd: Path, action: dict, epoch: str) -> dict:
        kind = action["action"]
        tag = (binding["devWorkspaceId"], binding["workspaceGeneration"], binding["operationId"], binding["checkoutId"], epoch)
        owned = self.manager.controlled_terminal(tag)
        if kind == "attach":
            return ({"ok": True, "terminal": owned} if owned is not None
                    else {"ok": False, "code": "workspace_control_terminal_unavailable"})
        if kind == "open":
            if owned is not None:
                return {"ok": True, "terminal": owned}
            dimensions = self._size(action, default=True)
            if dimensions is None:
                return {"ok": False, "code": "workspace_control_action_denied"}
            async def emit(event):
                await self._send_event(binding, epoch, event)
            try:
                opened = await self.manager.open_terminal(
                    cwd=cwd, session_id=binding["sessionId"], emit=emit, cols=dimensions[0], rows=dimensions[1],
                    control_binding=tag,
                )
            except (OSError, RuntimeError):
                return {"ok": False, "code": "workspace_control_terminal_unavailable"}
            return {"ok": True, "terminal": opened}
        if owned is None or action.get("terminalId") != owned["terminalId"]:
            return {"ok": False, "code": "workspace_control_terminal_unavailable"}
        terminal_id = owned["terminalId"]
        try:
            if kind == "input":
                data = action.get("data")
                if not isinstance(data, str) or not 1 <= len(data) <= 4096:
                    return {"ok": False, "code": "workspace_control_action_denied"}
                await self.manager.send_input(terminal_id, data)
            elif kind == "signal":
                await self.manager.send_signal(terminal_id, "SIGINT")
            elif kind == "resize":
                dims = self._size(action)
                if dims is None:
                    return {"ok": False, "code": "workspace_control_action_denied"}
                self.manager.resize_terminal(terminal_id, *dims)
            elif kind == "close":
                await self.manager.close_terminal(terminal_id)
        except (KeyError, OSError, RuntimeError):
            return {"ok": False, "code": "workspace_control_action_unconfirmed"}
        return {"ok": True, "terminal": owned}

    @staticmethod
    def _size(action, *, default=False):
        cols, rows = action.get("cols"), action.get("rows")
        if cols is None and rows is None and default:
            return (100, 28)
        return (cols, rows) if type(cols) is int and type(rows) is int and 20 <= cols <= 300 and 6 <= rows <= 120 else None
