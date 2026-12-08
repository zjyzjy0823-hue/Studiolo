"""AgentNode 守护进程主循环：连接 Core WSS、响应会话与审批指令、启动直传端点。"""

import asyncio
from collections import OrderedDict, deque
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import platform as py_platform
import re
import socket
import sqlite3
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import uvicorn
import websockets

from .adapters.antigravity import AntigravityAdapter
from .adapters.dsh import DshAdapter
from .adapters.mock import MockAdapter
from .adapters.base import (
    AgentAdapter, ApprovalCallback, EventEmitter, compaction_frame, compaction_record, merge_prompt_with_attachments,
)
from .adapters.codex import CodexAdapter
from .adapters.hermes import HermesAdapter
from .adapters.hermes_ws import HermesWsAdapter, ProviderError, ResumeTimeoutError
from .adapters.jsonrpc import JsonRpcError
from .adapters.openclaw import OpenClawAdapter
from .adapters.opencode import OpenCodeAdapter, OpenCodeOrchModelUnavailable
from .adapters.registry import build_adapter_registry
from .alist_publish import LinkPublisher, PublishResult
from .audit import audit_event
from .config import NodeConfig, PathOutsideAllowedRootsError, detect_lan_urls, ensure_allowed_path
from .core_ingest import CoreIngestUploader
from .crypto_chunks import generate_file_key
from .hermes_process import completion_exit_code, completion_process, started_background_process
from .hermes_media import CAPABILITY as HERMES_MEDIA_CAPABILITY, MediaError, relay_hermes_attachment
from .maintenance import MaintenanceFence
from .orch import DISPATCH_V2, WORKTREE_V1, OrchDispatcher, StartPrompt
from .terminal_session import TerminalManager
from .workspace_control import ATTACH_V1, CONTROL_V1, PRIVATE_OUTPUT_V1, WorkspaceTerminalControl
from .workspace_planner import CAPABILITY as PLAN_V1, RESULT as PLAN_RESULT, WorkspacePlanner, uuid_text as planner_uuid
from .port_preview import PortPreviewManager
from .session_events import (
    DEFAULT_WINDOW_MESSAGES,
    DEFAULT_WINDOW_TURNS,
    MAX_SESSION_SEQ,
    MAX_WINDOW_LIMIT,
    EventStore,
    PromptEvents,
    SessionEventLog,
    resolve_before_cursor,
    window_messages,
    window_snapshot,
)
from .transfer import (
    DirectArtifactStore,
    create_direct_transfer_app,
    download_and_decrypt_artifact,
    publish_file_artifact,
)
from .workspace_tools import (
    create_git_checkpoint,
    discover_workspace_skills,
    get_file_git_blame,
    get_workspace_diff,
    git_commit_changes,
    list_workspace_files,
    list_workspace_tree,
    load_workspace_rules,
    merge_worktree_to_base,
    open_workspace_external,
    read_workspace_file,
    restore_git_checkpoint,
    revert_diff_hunk,
    revert_workspace_files,
    write_workspace_file,
)
from .worktree import OrchCheckout, current_session_ref, project_identity, recover_session_worktree, remove_session_worktree


_LOG = logging.getLogger(__name__)
_PROJECT_PERMISSION_MODES = ("default", "read", "deny")
_CONFIG_SECRET_KEYS = frozenset({
    "api_key", "apikey", "token", "secret", "password", "credential", "authorization", "cookie",
})
_CONFIG_SECRET_FRAGMENTS = ("token", "secret", "password", "credential", "authorization", "cookie", "api_key", "apikey")
_PROVIDER_READS = {
    "provider.account.read": ("read_account", "ProviderAccountSnapshot", "account", "账号信息"),
    "provider.usage.read": ("read_usage", "ProviderUsageSnapshot", "usage", "用量信息"),
    "provider.auth.read": ("read_auth_status", "ProviderAuthSnapshot", "auth", "认证状态"),
    "provider.service.status": ("service_status", "ProviderServiceSnapshot", "service", "服务状态"),
}
_EXTERNAL_PROCESS_REFERENCE = re.compile(r"\b(proc_[A-Za-z0-9_-]+)\b")
_EXTERNAL_PROCESS_EXIT = re.compile(r"\bexit(?: code)?[ :]+(-?\d+)\b", re.IGNORECASE)


def _is_secret_config_key(key: object) -> bool:
    lowered = str(key).lower()
    return lowered in _CONFIG_SECRET_KEYS or any(fragment in lowered for fragment in _CONFIG_SECRET_FRAGMENTS)


def _redact_config(value: Any, depth: int = 0) -> Any:
    if depth >= 8 and isinstance(value, (dict, list)):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _is_secret_config_key(key) else _redact_config(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_config(item, depth + 1) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)[:500]


@dataclass
class SessionStream:
    stream_id: str = ""
    sequence: int = 0
    turn_start: int = 0
    run_id: str | None = None
    byte_count: int = 0
    events: deque[tuple[int, dict[str, Any]]] = field(default_factory=deque)
    last_event_at: float = field(default_factory=time.monotonic)
    epoch: str = field(default="", kw_only=True)

    def __post_init__(self) -> None:
        self.epoch = self.epoch or self.stream_id or uuid4().hex
        self.stream_id = self.epoch

    def append(self, event: dict[str, Any], *, sequence: int | None = None) -> dict[str, Any]:
        self.last_event_at = time.monotonic()
        self.sequence = self.sequence + 1 if sequence is None else sequence
        frame = {
            **event, "epoch": self.epoch, "seq": self.sequence,
            "sequence": self.sequence, "streamId": self.epoch,
        }
        size = len(json.dumps(frame, ensure_ascii=False).encode("utf-8"))
        self.events.append((size, frame))
        self.byte_count += size
        while len(self.events) > 500 or self.byte_count > 4 * 1024 * 1024:
            self.byte_count -= self.events.popleft()[0]
        return frame


@dataclass
class CompactionUsage:
    prev_used: int | None = None
    prev_capacity: int | None = None
    prev_model: str | None = None
    prev_estimated: bool | None = None
    turns_seen: int = 0
    last_authoritative_at: float | None = None
    last_manual_compact_at: float = -math.inf
    last_model_change_at: float | None = None
    model: str | None = None
    run_id: str | None = None
    authoritative_run_id: str | None = None
    authoritative_compaction: dict[str, Any] | None = None
    inferred_run_id: str | None = None


def _coerce_external_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    if type(value) is int:
        return str(value)
    return None


def _stringify_external_output(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _extract_external_duration_ms(payload: dict[str, Any]) -> int | None:
    raw_ms = payload.get("durationMs")
    if raw_ms is None:
        raw_ms = payload.get("duration_ms")
    if type(raw_ms) in (int, float) and math.isfinite(raw_ms) and raw_ms >= 0:
        return int(raw_ms)
    raw_s = payload.get("duration_s")
    if type(raw_s) in (int, float) and math.isfinite(raw_s) and raw_s >= 0:
        return int(raw_s * 1000)
    return None


def map_external_gateway_event(
    session_id: str,
    params: dict[str, Any],
    run_id: str,
    *,
    provider: str = "hermes",
) -> dict[str, Any] | None:
    """将 Hermes 网关原生事件映射为客户端现有可渲染帧；无法识别或脏数据返回 None。"""
    if (not isinstance(session_id, str) or not session_id.strip()
            or not isinstance(params, dict)
            or not isinstance(run_id, str) or not run_id.strip()):
        return None
    event_type = params.get("type")
    if not isinstance(event_type, str) or not event_type:
        return None
    raw_payload = params.get("payload")
    if raw_payload is None:
        if event_type in ("turn.completed", "turn.ended", "message.complete"):
            payload: dict[str, Any] = {}
        else:
            return None
    elif isinstance(raw_payload, dict):
        payload = raw_payload
    else:
        return None

    if event_type == "status.update" and payload.get("kind") == "compacted":
        return {"type": "SessionCompacted", "runId": run_id, "sessionId": session_id, "provider": provider}

    if event_type == "agent.terminal.output" or (
        event_type == "status.update" and payload.get("kind") == "process"
    ):
        chunk = event_type == "agent.terminal.output"
        output = payload.get("chunk" if chunk else "text")
        if not isinstance(output, str) or not (output if chunk else output.strip()):
            return None
        process_id = _coerce_external_id(payload.get("process_id") or (payload.get("session_id") if chunk else None))
        if not process_id and not chunk and (match := _EXTERNAL_PROCESS_REFERENCE.search(output)):
            process_id = match[1]
        exit_code = payload.get("exit_code")
        if type(exit_code) is not int and not chunk and (match := _EXTERNAL_PROCESS_EXIT.search(output)):
            exit_code = int(match[1])
        return {
            "type": "BackgroundProcessUpdate",
            "sessionId": session_id, "provider": provider,
            "processStatus": "output" if chunk else "status",
            "output": output,
            **({"processId": process_id} if process_id else {}),
            **({"exitCode": exit_code} if type(exit_code) is int else {}),
        }

    if event_type in ("message.delta", "message.token", "message.interim"):
        if payload.get("already_streamed"):
            return None
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return None
        return {
            "type": "TextDelta",
            "text": text,
            "runId": run_id,
            "requestId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }

    if event_type in ("reasoning.delta", "thinking.delta", "reasoning.available"):
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return None
        return {
            "type": "ThoughtDelta",
            "text": text,
            "runId": run_id,
            "requestId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }

    if event_type == "tool.start":
        call_id = _coerce_external_id(
            payload.get("call_id") or payload.get("tool_id") or payload.get("tool_call_id")
        )
        if call_id is None:
            return None
        raw_name = payload.get("name") or payload.get("tool_name")
        name = raw_name if isinstance(raw_name, str) and raw_name else "tool"
        args = payload.get("args")
        frame: dict[str, Any] = {
            "type": "ToolCall",
            "callId": call_id,
            "name": name,
            "status": "running",
            "args": args,
            "runId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }
        if args is not None:
            frame["input"] = args
        return frame

    if event_type == "tool.progress":
        call_id = _coerce_external_id(
            payload.get("call_id") or payload.get("tool_id") or payload.get("tool_call_id")
        )
        if call_id is None:
            return None
        raw_name = payload.get("name") or payload.get("tool_name")
        name = raw_name if isinstance(raw_name, str) and raw_name else None
        raw_output = payload.get("output")
        if raw_output is None:
            raw_output = payload.get("message")
        return {
            "type": "ToolCallUpdate",
            "callId": call_id,
            "name": name,
            "status": "running",
            "output": _stringify_external_output(raw_output),
            "durationMs": _extract_external_duration_ms(payload),
            "runId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }

    if event_type == "tool.complete":
        call_id = _coerce_external_id(
            payload.get("call_id") or payload.get("tool_id") or payload.get("tool_call_id")
        )
        if call_id is None:
            return None
        raw_name = payload.get("name") or payload.get("tool_name")
        name = raw_name if isinstance(raw_name, str) and raw_name else None
        result = payload.get("result")
        error_val = payload.get("error") or (result.get("error") if isinstance(result, dict) else None)
        is_error = bool(
            error_val
            or payload.get("is_error")
            or payload.get("ok") is False
            or payload.get("status") in ("error", "failed")
        )
        raw_output = payload.get("output")
        if raw_output is None:
            raw_output = payload.get("result_text")
        if raw_output is None:
            raw_output = result
        if raw_output is None:
            raw_output = payload.get("summary")
        if raw_output is None and is_error:
            raw_output = error_val
        frame = {
            "type": "ToolCallUpdate",
            "callId": call_id,
            "name": name,
            "status": "error" if is_error else "completed",
            "output": _stringify_external_output(raw_output),
            "durationMs": _extract_external_duration_ms(payload),
            "runId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }
        if name in (None, "terminal") and (process_id := started_background_process(result, raw_output)):
            frame["processId"] = process_id
        if is_error and error_val is not None:
            frame["error"] = _stringify_external_output(error_val)
        return frame

    if event_type in ("turn.completed", "turn.ended", "message.complete") or (
        event_type == "session.info" and payload.get("running") is False
    ):
        raw_usage = payload.get("turn_usage")
        usage = {
            target: raw_usage[source] for source, target in (("input", "inputTokens"), ("output", "outputTokens"))
            if type(raw_usage.get(source)) is int and raw_usage[source] >= 0
        } if isinstance(raw_usage, dict) else {}
        return {
            "type": "Completed",
            **({"usage": usage} if usage else {}),
            **({"durationMs": duration} if (duration := _extract_external_duration_ms(payload)) is not None else {}),
            "runId": run_id,
            "sessionId": session_id,
            "provider": provider,
        }

    return None


class AgentNodeDaemon:
    """运行在每台受控机器上的轻量级节点守护进程。"""

    def __init__(
        self,
        config: NodeConfig,
        *,
        adapters: dict[str, AgentAdapter] | None = None,
        staging_dir: Path | None = None,
    ) -> None:
        self.config = config
        self._maintenance = MaintenanceFence.from_environment()
        self._maintenance_node_id: str | None = None
        self._maintenance_heartbeat: float | None = None
        self._maintenance_dispatch_tasks: set[asyncio.Task] = set()
        self._maintenance_used_stdio: set[str] = set()
        self._maintenance_last_routes: list[dict[str, Any]] = []
        self.adapters = adapters if adapters is not None else build_adapter_registry(config)
        self.staging_dir = staging_dir or (Path(tempfile.gettempdir()) / "studiolo-node-direct")
        self.direct_store = DirectArtifactStore(self.staging_dir) if config.direct.enabled else None
        self.terminal_manager = TerminalManager(config.allowed_roots)
        self.port_previews = PortPreviewManager(guard_app=self._maintenance.guard_app if self._maintenance else None)
        self._pending_approvals: dict[str, asyncio.Future[str]] = {}
        self._pending_approval_cmds: dict[str, str] = {}
        self._pending_approval_events: dict[str, dict[str, Any]] = {}
        self._pending_form_events: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._session_allowed_commands: dict[tuple[str, str], set[str]] = {}
        self._trust_file = self.staging_dir / "trust-allowlist.json"
        self._trust_patterns: list[str] = self._load_trust_patterns()
        self._session_cwds: dict[tuple[str, str], Path] = {}
        self._session_worktrees: dict[tuple[str, str], tuple[Path, Path]] = {}
        self._checkpoints: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._checkpoint_order: dict[tuple[str, str], list[str]] = {}
        self._active_runs: set[tuple[str, str]] = set()
        self._compacting_sessions: set[tuple[str, str]] = set()
        self._compaction_done: dict[tuple[str, str], asyncio.Event] = {}
        self._compaction_usage: dict[tuple[str, str], CompactionUsage] = {}
        self._session_streams: OrderedDict[tuple[str, str], SessionStream] = OrderedDict()
        self._command_db = (staging_dir or Path.home() / ".studiolo" / "agent-node") / "chat-commands.sqlite3"
        self._project_permissions_file = self._command_db.with_name("project-permissions.json")
        self._project_permissions = self._load_project_permissions()
        self.workspace_planner = WorkspacePlanner(config)
        self._planner_connection: tuple[Any, str] | None = None
        self._adapter_capabilities: dict[str, tuple[str, ...]] = {}
        self._alist_publisher: LinkPublisher | None = (
            LinkPublisher(config.alist) if config.alist is not None else None
        )
        self._alist_cache: dict[tuple[str, int, int], PublishResult] = {}
        self._command_scope = sha256(f"{config.core_url}\n{config.node_token}".encode()).hexdigest()
        self._send_lock = asyncio.Lock()
        self._ws: Any = None
        self._external_run_ids: dict[str, str] = {}
        self._external_run_started_at: dict[str, int] = {}
        self._external_run_causes: dict[str, str] = {}
        self._external_provider_turns: dict[str, str] = {}
        self._last_external_run_ids: dict[str, str] = {}
        self._external_run_seq: dict[str, tuple[int, int]] = {}
        self._external_event_tasks: set[asyncio.Task[None]] = set()
        session_events_setting = os.getenv("STUDIOLO_SESSION_EVENTS", "1").strip().lower()
        self._session_event_log = (
            None if session_events_setting in {"0", "false", "off"} else SessionEventLog(EventStore())
        )
        self._orch_dispatcher = OrchDispatcher(
            config=config, send_prompt=self.send_orch_prompt, session_busy=self._session_busy,
            core_url=config.core_url, node_token=config.node_token,
            journal_path=self._command_db.with_name("orch-dispatches.sqlite3"),
            supports_worktree=self._supports_orch_worktree,
        )
        self.workspace_terminal_control = WorkspaceTerminalControl(
            config, self.terminal_manager, self._orch_dispatcher,
            lambda: self._session_event_log, self._emit_workspace_terminal,
        )
        self._core_ingest_store: EventStore | None = None
        self._core_ingest: CoreIngestUploader | None = None
        if config.core_ingest_enabled:
            # Use an independent connection so backlog reads avoid the chat writer's lock.
            path = self._session_event_log.store.path if self._session_event_log is not None else None
            self._core_ingest_store = EventStore(path)
            self._core_ingest = CoreIngestUploader(
                self._core_ingest_store, config.core_url, config.node_token,
                interval=config.core_ingest_interval_seconds,
                background_guard=self._maintenance.admit_background if self._maintenance else None,
            )
        self._register_external_event_handlers()

    def _maintenance_unsupported_gateway(self) -> bool:
        # Actual built-in adapter instances, not a name, external "idle" cache,
        # provider reply, or a caller-supplied assertion.
        return any(type(adapter) in (HermesWsAdapter, OpenCodeAdapter, OpenClawAdapter) or
                   type(adapter) is HermesAdapter and (adapter.mode != "acp" or bool(adapter.serve_url))
                   for adapter in self.adapters.values())

    def _refresh_maintenance(self, heartbeat: float | None) -> None:
        self._maintenance.refresh(self._maintenance_idle, self._maintenance_node_id, heartbeat,
                                  unsupported_gateway=self._maintenance_unsupported_gateway())

    def _maintenance_idle(self) -> bool:
        # There is no provider-wide drain primitive for Hermes WS/gateway,
        # OpenCode, or OpenClaw. A cached empty list (or failed probe) is not
        # authoritative. Never accept extension/plugin declarations here.
        managed = self._maintenance.home / '.studiolo-core'
        if any(root.is_relative_to(managed) or managed.is_relative_to(root) for root in self.config.allowed_roots):
            # Workspace file APIs must not have access to the controller's proof
            # files, release pointers, configuration or backup material.
            return False
        for name, adapter in self.adapters.items():
            if type(adapter) is MockAdapter:
                if adapter._active_runs:
                    return False
            elif type(adapter) is DshAdapter:
                if any(p.returncode is None for p in (*adapter._owned_children, *adapter._procs.values())):
                    return False
            elif (type(adapter) in (CodexAdapter, AntigravityAdapter)
                  or type(adapter) is HermesAdapter and adapter.mode == 'acp' and not adapter.serve_url):
                # A persistent stdio server can emit late callbacks or own
                # descendants after a turn. V1 only certifies untouched ones.
                if name in self._maintenance_used_stdio or adapter._proc is not None:
                    return False
            else:
                return False
        orch = self._orch_dispatcher
        return not (
            self._active_runs or self._compacting_sessions or self._external_run_ids or self._external_event_tasks
            or self._pending_approvals or self._pending_form_events
            or orch._preparing or orch._worktree_preparing or orch._dispatches or orch._reports
            or self.port_previews._opening or self.port_previews._leases
            or any(not terminal._closed or any(not t.done() for t in terminal._reader_tasks)
                   for terminal in self.terminal_manager._sessions.values())
            # Issued direct-transfer tickets live in process memory. Do not
            # invalidate them, even between requests for successive chunks.
            or self.direct_store is not None and self.direct_store.artifacts
        )

    def _maintenance_continuation(self, frame: dict, orch_prompt: bool) -> bool:
        cmd = frame.get('type')
        key = (str(frame.get('provider') or 'mock'), str(frame.get('sessionId') or ''))
        if orch_prompt and cmd == 'prompt.send':
            # Only a nested continuation of this same already-admitted dispatch.
            return asyncio.current_task() in self._maintenance_dispatch_tasks
        if cmd == 'permission.respond':
            return str(frame.get('callId') or '') in self._pending_approvals
        if cmd == 'form.reply':
            return (*key, str(frame.get('formId') or '')) in self._pending_form_events
        if cmd == 'prompt.cancel':
            return key in self._active_runs
        if cmd == 'session.subscribe':
            return (key in self._active_runs or key in self._compacting_sessions
                    or key[0] == 'hermes' and key[1] in self._external_run_ids
                    or any(k[:2] == key for k in self._pending_form_events)
                    or any((row.get('provider'), row.get('sessionId')) == key
                           for row in self._pending_approval_events.values()))
        if cmd in ('terminal.signal', 'terminal.close'):
            current = self.terminal_manager._sessions.get(str(frame.get('terminalId') or ''))
            return bool(current and not current._closed)
        if cmd in ('workspace.control.probe', 'workspace.control.action'):
            terminal = frame.get('terminal')
            live = any(not entry._closed for tid, entry in self.terminal_manager._sessions.items()
                       if tid in self.terminal_manager._managed)
            return live and (cmd == 'workspace.control.probe' or (
                isinstance(terminal, dict) and terminal.get('action') in ('attach', 'signal', 'close')))
        return False

    async def _maintenance_reply(self, ws, frame, node_id):
        # Never synthesize a Failed session-log event for a run that we didn't
        # start. Give multiplexed control RPCs their own typed negative reply.
        cmd, rpc = str(frame.get('type') or ''), frame.get('_rpcId')
        error = {'ok': False, 'code': 'node_maintenance'}
        if cmd == 'workspace.plan_draft':
            if (not self._planner_connection or self._planner_connection != (ws, node_id)
                    or not planner_uuid(rpc) or '_clientConnId' in frame or 'requestId' in frame):
                return
            reply = {'type': PLAN_RESULT, '_rpcId': rpc, 'result': {'ok': False, 'code': 'planner_busy'}}
        elif isinstance(rpc, str) and rpc:
            if cmd.startswith('workspace.control.'):
                reply = {'type': 'WorkspaceControlResult', '_rpcId': rpc, 'result': error}
            elif cmd in ('session.snapshot', 'session.events.since', 'session.older', 'orch.session.read',
                         'session.processes', 'session.subagents'):
                reply = {'type': 'SessionReplayResult', '_rpcId': rpc, 'result': error}
            else:
                response = {'orch.dispatch': 'OrchDispatchResult', 'hermes.media.relay': 'HermesMediaResult',
                            'subscription.quota.read': 'SubscriptionQuotaResult'}.get(cmd)
                if cmd.startswith('cron.'):
                    response = 'CronRpcResult'
                if not response:
                    return
                reply = {'type': response, '_rpcId': rpc, **error}
        else:
            reply = {'type': 'Failed', 'code': 'node_maintenance', 'message': '节点正在维护，请稍后重试'}
            for k in ('requestId', '_clientConnId'):
                if isinstance(frame.get(k), str):
                    reply[k] = frame[k]
        async with self._send_lock:
            await ws.send(json.dumps(reply, ensure_ascii=False))

    async def _maintenance_monitor(self):
        while True:
            self._refresh_maintenance(self._maintenance_heartbeat)
            await asyncio.sleep(1)

    def _session_busy(self, key: tuple[str, str]) -> bool:
        return key in self._active_runs or key in self._compacting_sessions

    def _supports_orch_worktree(self, provider: str) -> bool:
        return getattr(self.adapters.get(provider), "supports_orch_worktree", False) is True

    async def send_orch_prompt(
        self, provider: str, session_id: str | None, prompt: str, cwd: str | None, session_fields: dict[str, str],
        *, checkout: OrchCheckout | None = None, model: str | None = None,
    ) -> tuple[str, StartPrompt]:
        """Prepare a session and defer prompt.send until Core has its reply."""
        if cwd is not None:
            cwd = str(ensure_allowed_path(cwd, self.config.allowed_roots))
        meta = None
        if not session_id:
            adapter = self.adapters[provider]
            if checkout is None:
                meta = await adapter.open_session(cwd=cwd or str(self.config.allowed_roots[0]))
            else:
                meta = await adapter.open_orch_session(cwd=str(checkout.cwd))
                actual = meta.get("cwd")
                if not isinstance(actual, str) or ensure_allowed_path(actual, self.config.allowed_roots) != checkout.cwd:
                    raise ValueError("Provider did not bind to the isolated working directory")
                meta = {**meta, "worktreePath": str(checkout.path)}
            session_id = meta["sessionId"]
            if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 255:
                raise ValueError("Invalid session ID returned by provider")
            meta = await asyncio.to_thread(self._remember_session_checkout, provider, meta, new=True)
            if checkout is not None:
                self._session_cwds[(provider, session_id)] = checkout.cwd
        elif provider not in self.adapters:
            raise ValueError("Provider not enabled")

        async def start(ws: Any, dispatch_id: str) -> None:
            scope = {"provider": provider, "sessionId": session_id, "requestId": dispatch_id}
            try:
                if checkout is not None and (
                    not checkout.cwd.is_dir() or ensure_allowed_path(checkout.cwd, self.config.allowed_roots) != checkout.cwd
                ):
                    raise ValueError("Isolated worktree is no longer present")
                if meta is not None:
                    await self._send_ws(ws, {"type": "SessionOpened", **meta, **session_fields, **scope})
                    # Do not use OpenCode's ordinary, proxy-aware session
                    # methods for this strictly local execution path.
                    if checkout is None or provider != "opencode":
                        try:
                            await adapter.rename_session(session_id=session_id, title=session_fields["title"])
                        except Exception:
                            _LOG.debug("Could not rename orchestration session")
                await self.handle_command(ws, {
                    "type": "prompt.send", **scope, "text": prompt,
                    **({"cwd": cwd} if cwd is not None else {}),
                    **({"_orchWorktreeCwd": str(checkout.cwd)} if checkout is not None else {}),
                    **({"options": {"model": model}} if model is not None else {}),
                }, _orch_prompt=True)
            except Exception:
                with suppress(OSError, websockets.ConnectionClosed):
                    await self._send_ws(ws, {
                        "type": "Failed", **scope, "runId": dispatch_id,
                        "code": "node_execution_error", "message": "Could not run orchestration prompt",
                    })

        return session_id, start

    async def _session_stream_head(self, session_id: str) -> tuple[str, int] | None:
        if self._session_event_log is None:
            return None
        store = self._session_event_log.store

        def read_head() -> tuple[str, int]:
            epoch = store.epoch()
            return epoch, store.max_seq(session_id, epoch)

        return await asyncio.to_thread(read_head)

    async def _session_running(self, adapter: Any, key: tuple[str, str]) -> tuple[bool, int | None]:
        # 本地登记优先；未登记且 adapter 是 HermesWsAdapter 时用 session_running() 兜底。
        if key in self._active_runs:
            return True, None
        _, sid = key
        probed_state: bool | None = None
        if sid and isinstance(adapter, HermesWsAdapter):
            with suppress(Exception):
                probed_state = await adapter.session_running(session_id=sid)
        # A local run can start while the probe is in flight.
        if key in self._active_runs:
            return True, None
        if probed_state is True:
            raw_started = adapter.cached_turn_started_at(sid)
            turn_started_at = (
                int(raw_started)
                if type(raw_started) in (int, float) and math.isfinite(raw_started)
                else None
            )
            return True, turn_started_at
        if probed_state is False and isinstance(adapter, HermesWsAdapter):
            self._clear_external_run(sid)
        return False, None

    def _clear_external_run(self, session_id: str) -> int | None:
        self._external_run_ids.pop(session_id, None)
        self._external_run_causes.pop(session_id, None)
        self._external_provider_turns.pop(session_id, None)
        return self._external_run_started_at.pop(session_id, None)

    def _register_external_event_handlers(self) -> None:
        for adapter in self.adapters.values():
            if isinstance(adapter, HermesWsAdapter):
                adapter.on_session_event = self._on_external_session_event
            elif isinstance(adapter, CodexAdapter):
                adapter.on_external_compaction = self._on_external_codex_compaction

    async def _on_external_codex_compaction(self, frame: dict[str, Any]) -> None:
        self._queue_external_frame(self._ws, frame)

    def _next_external_run_id(self, session_id: str, params: dict[str, Any]) -> str:
        existing = self._external_run_ids.get(session_id)
        payload = params.get("payload")
        process_id = completion_process(payload) if isinstance(payload, dict) else None
        if process_id and self._external_run_causes.get(session_id) != process_id:
            if (exit_code := completion_exit_code(payload)) is not None:
                self._queue_external_frame(self._ws, {
                    "type": "BackgroundProcessUpdate", "provider": "hermes", "sessionId": session_id,
                    "processId": process_id, "exitCode": exit_code, "processStatus": "exited",
                })
        if existing is not None:
            if process_id and self._external_run_causes.get(session_id) != process_id:
                self._external_run_causes[session_id] = process_id
                self._queue_external_frame(self._ws, {
                    "type": "ExternalRunLinked", "provider": "hermes", "sessionId": session_id,
                    "runId": existing, "causedByProcessId": process_id,
                })
            return existing
        turn_started_at: float | None = None
        hermes = self.adapters.get("hermes")
        if isinstance(hermes, HermesWsAdapter):
            with suppress(Exception):
                turn_started_at = hermes.cached_turn_started_at(session_id)
        if turn_started_at is None and isinstance(params, dict):
            payload = params.get("payload")
            raw_started = params.get("turn_started_at")
            if raw_started is None and isinstance(payload, dict):
                raw_started = payload.get("turn_started_at")
            if type(raw_started) in (int, float) and math.isfinite(raw_started) and raw_started > 0:
                turn_started_at = float(raw_started)
        now = time.time()
        started_at = (
            turn_started_at
            if isinstance(turn_started_at, (int, float)) and math.isfinite(turn_started_at) and turn_started_at > 0
            else now
        )
        stamp = int(started_at)
        last_stamp, counter = self._external_run_seq.get(session_id, (0, 0))
        last_run = self._last_external_run_ids.get(session_id)
        if last_run and (match := re.fullmatch(r"external-(\d+)(?:-(\d+))?", last_run)):
            last_stamp, counter = max((last_stamp, counter), (int(match[1]), int(match[2] or 0)))
        stamp, counter = (last_stamp, counter + 1) if stamp <= last_stamp else (stamp, 0)
        self._external_run_seq[session_id] = (stamp, counter)
        run_id = f"external-{stamp}" + (f"-{counter}" if counter else "")
        self._external_run_ids[session_id] = run_id
        self._external_run_started_at[session_id] = int(started_at * 1000)
        self._last_external_run_ids[session_id] = run_id
        self._external_run_causes.pop(session_id, None)
        if process_id:
            self._external_run_causes[session_id] = process_id
        # Send the actual external execution boundary; clients must not match it to the outbox.
        self._queue_external_frame(self._ws, {
            "type": "ExternalRunStarted", "provider": "hermes", "sessionId": session_id,
            "runId": run_id, "requestId": run_id, "startedAt": int(started_at * 1000),
            "source": "continuation",
            **({"causedByProcessId": process_id} if process_id else {}),
        })
        return run_id

    def _queue_external_frame(self, ws: Any, frame: dict[str, Any]) -> None:
        if ws is None and self._session_event_log is None:
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._dispatch_external_frame(ws, frame))
        self._external_event_tasks.add(task)
        task.add_done_callback(self._external_event_tasks.discard)

    async def _dispatch_external_frame(self, ws: Any, frame: dict[str, Any]) -> None:
        try:
            await self._send_ws(ws, frame, forward=ws is not None)
        except (OSError, websockets.ConnectionClosed):
            _LOG.debug("External frame dropped on closed Core websocket")
        except Exception:
            _LOG.debug("Failed to forward external session event", exc_info=True)

    async def _confirm_external_hermes_compaction(
        self, session_id: str, params: dict[str, Any], run_id: str | None,
    ) -> None:
        try:
            hermes = self.adapters.get("hermes")
            if isinstance(hermes, HermesWsAdapter) and (frame := await hermes.compaction_from_transcript(session_id)):
                run_id = run_id or self._next_external_run_id(session_id, params)
                await self._dispatch_external_frame(self._ws, {
                    **frame, "provider": "hermes", "sessionId": session_id, "runId": run_id,
                })
        except Exception:
            _LOG.debug("Failed to confirm external Hermes compaction", exc_info=True)

    def _on_external_session_event(self, session_id: str, params: dict[str, Any]) -> None:
        try:
            if not isinstance(session_id, str) or not session_id.strip() or not isinstance(params, dict):
                return
            event_type = params.get("type")
            payload = params.get("payload")
            # Local prompt handling already forwards model/tool data, not independent process activity.
            if ("hermes", session_id) in self._active_runs and not (
                event_type == "agent.terminal.output"
                or (event_type == "status.update" and isinstance(payload, dict) and payload.get("kind") == "process")
            ):
                return
            provider_turn = _coerce_external_id(params.get("admission_id"))
            bound = self._external_provider_turns.get(session_id)
            if event_type == "message.start":
                if provider_turn and bound and provider_turn != bound:
                    self._clear_external_run(session_id)
                if provider_turn:
                    self._external_provider_turns[session_id] = provider_turn
                self._next_external_run_id(session_id, params)
                return
            if event_type == "session.info" and isinstance(payload, dict):
                running = payload.get("running")
                if running is True:
                    self._next_external_run_id(session_id, params)
                    return
                if running is False and session_id not in self._external_run_ids:
                    return
            if provider_turn and bound and provider_turn != bound:
                return
            run_id = self._external_run_ids.get(session_id)
            frame = map_external_gateway_event(session_id, params, run_id or "__probe__")
            if frame is None:
                return
            if frame["type"] == "SessionCompacted":
                if ("hermes", session_id) not in self._compacting_sessions:
                    task = asyncio.create_task(self._confirm_external_hermes_compaction(session_id, params, run_id))
                    self._external_event_tasks.add(task)
                    task.add_done_callback(self._external_event_tasks.discard)
                return
            if frame["type"] == "BackgroundProcessUpdate":
                self._queue_external_frame(self._ws, frame)
                return
            if run_id is None:
                if frame["type"] == "Completed":
                    return
                run_id = self._next_external_run_id(session_id, params)
                frame["runId"] = run_id
                if "requestId" in frame:
                    frame["requestId"] = run_id
            if frame["type"] == "Completed":
                started_at = self._clear_external_run(session_id)
                if started_at is not None:
                    frame["durationMs"] = frame.get("durationMs", max(0, int(time.time() * 1000) - started_at))
            self._queue_external_frame(self._ws, frame)
        except Exception:
            _LOG.debug("Skipping invalid external Hermes session event", exc_info=True)

    def _load_trust_patterns(self) -> list[str]:
        try:
            if self._trust_file.is_file():
                data = json.loads(self._trust_file.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [str(x).strip() for x in data if isinstance(x, str) and x.strip()][:100]
        except Exception:
            pass
        return []

    def _save_trust_patterns(self) -> None:
        try:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            self._trust_file.write_text(json.dumps(self._trust_patterns, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load_project_permissions(self) -> dict[Path, str]:
        try:
            data = json.loads(self._project_permissions_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or any(mode not in _PROJECT_PERMISSION_MODES for mode in data.values()):
            raise ValueError("项目权限配置无效")
        return {Path(path): mode for path, mode in data.items()}

    def _set_project_permission(self, directory: Path, mode: str) -> None:
        policies = dict(self._project_permissions)
        if mode == "inherit":
            policies.pop(directory, None)
        else:
            policies[directory] = mode
        self._project_permissions_file.parent.mkdir(parents=True, exist_ok=True)
        pending = self._project_permissions_file.with_suffix(f".{uuid4().hex}.tmp")
        try:
            pending.write_text(json.dumps({str(path): value for path, value in policies.items()}, ensure_ascii=False), encoding="utf-8")
            pending.replace(self._project_permissions_file)
        finally:
            pending.unlink(missing_ok=True)
        self._project_permissions = policies

    async def _resolve_run_permissions(
        self, provider: str, session_id: str, adapter: AgentAdapter, options: dict[str, Any],
    ) -> dict[str, Any]:
        mode = options.get("permissionOverride")
        if mode is not None and mode not in _PROJECT_PERMISSION_MODES:
            raise ValueError("会话的临时权限设置无效")
        key = (provider, session_id)
        if self._project_permissions and key not in self._session_cwds and mode is None:
            # A resumed session can send a prompt before its directory has been announced.
            for page in range(1, 21):
                sessions = await adapter.list_sessions(page=page, limit=50)
                metadata = next((row for row in sessions if row.get("sessionId") == session_id), None)
                if metadata:
                    await asyncio.to_thread(self._remember_session_checkout, provider, metadata)
                    break
                if len(sessions) < 50:
                    break
            if key not in self._session_cwds:
                raise ValueError("无法核实当前会话的项目权限，请刷新节点会话列表或临时选择本会话权限")
        if mode is None:
            worktree = self._session_worktrees.get(key)
            directory = worktree[0] if worktree else self._session_cwds.get(key)
            if directory is not None:
                mode = next((self._project_permissions[path] for path in (directory, *directory.parents)
                             if path in self._project_permissions), None)
            if options.get("readOnly"):
                mode = "read"
            elif options.get("denyRequests") and mode not in (None, "read"):
                mode = "deny"
        if mode is None:
            return options
        if mode == "read" and provider not in ("codex", "mock"):
            raise ValueError("当前代理不支持项目的只读权限，请切换代理或选择本会话的临时权限")
        if mode == "deny":
            caps = self._adapter_capabilities.get(provider)
            if caps is None:
                caps = (await adapter.probe()).capabilities
                self._adapter_capabilities[provider] = caps
            if "approval" not in caps:
                raise ValueError("当前代理由宿主管理审批，请切换代理或选择本会话的临时权限")
        return {**options, "readOnly": mode == "read", "denyRequests": mode == "deny", "autoApprove": False}

    @staticmethod
    def _derive_trust_prefix(command: str) -> str:
        clean = " ".join(str(command or "").strip().split())
        if not clean or any(tok in clean for tok in ("&&", "||", ";", "|", "$(", "`", "\n", "\r", ">", "<")):
            return ""
        parts = clean.split(" ")
        head = parts[0].lower()
        if head in ("npm", "pnpm", "yarn", "git", "python", "python3", "cargo", "go") and len(parts) >= 2:
            return f"{parts[0]} {parts[1]}"
        return parts[0]

    def _is_command_trusted(self, command: str) -> bool:
        clean = " ".join(str(command or "").strip().split())
        if not clean or not self._trust_patterns:
            return False
        if any(tok in clean for tok in ("&&", "||", ";", "|", "$(", "`", "\n", "\r", ">", "<")):
            return False
        lower_cmd = clean.lower()
        for pat in self._trust_patterns:
            p = " ".join(pat.strip().lower().split())
            if not p:
                continue
            if lower_cmd == p or lower_cmd.startswith(f"{p} "):
                return True
        return False

    def _resolve_session_dir(
        self,
        provider: str,
        session_id: str | None = None,
        fallback_cwd: Any = None,
    ) -> Path:
        if session_id and (provider, session_id) in self._session_cwds:
            try:
                return ensure_allowed_path(self._session_cwds[(provider, session_id)], self.config.allowed_roots)
            except PathOutsideAllowedRootsError:
                pass
        if fallback_cwd:
            try:
                return ensure_allowed_path(str(fallback_cwd), self.config.allowed_roots)
            except PathOutsideAllowedRootsError:
                pass
        return ensure_allowed_path(self.config.allowed_roots[0], self.config.allowed_roots)

    def _remember_session_checkout(
        self, provider: str, meta: dict[str, Any], *, new: bool = False,
        projects: dict[Path, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        sid = str(meta.get("sessionId") or "")
        raw_cwd = meta.get("worktreePath") or meta.get("cwd")
        if not sid or not raw_cwd:
            return meta
        try:
            cwd = ensure_allowed_path(raw_cwd, self.config.allowed_roots)
        except (PathOutsideAllowedRootsError, OSError):
            return meta
        key = (provider, sid)
        self._session_cwds[key] = cwd
        worktree = None
        try:
            worktree = self._session_worktrees.get(key) or recover_session_worktree(cwd, self.config.allowed_roots)
            if worktree:
                self._session_worktrees[key] = worktree
                meta = {**meta, "worktreePath": str(worktree[1])}
            if new or worktree:
                meta = {**meta, "branch": current_session_ref(cwd)}
        except (RuntimeError, OSError, PathOutsideAllowedRootsError):
            pass
        if provider != "hermes" and cwd.is_dir():
            project_dir = worktree[0] if worktree else cwd
            cache = projects if projects is not None else {}
            if project_dir not in cache:
                cache[project_dir] = project_identity(project_dir, self.config.allowed_roots)
            meta = {**meta, **cache[project_dir]}
        return {**meta, "projectDirectory": str(worktree[0] if worktree else cwd)}

    async def probe_adapters(self) -> list[dict[str, Any]]:
        if self._maintenance is None:
            return await self._probe_adapters()
        if self._maintenance.held():
            # Core checks this capability before it can forward a managed terminal
            # close. Keep only already-known terminal routes during its lifetime;
            # never start provider probes or planner children to answer a heartbeat.
            if self.terminal_manager._managed:
                return [{**row, "capabilities": [cap for cap in row["capabilities"]
                                                    if cap in (CONTROL_V1, ATTACH_V1, PRIVATE_OUTPUT_V1)]}
                        for row in self._maintenance_last_routes if CONTROL_V1 in row["capabilities"]]
            return []
        with self._maintenance.work(latch_on_cancel=True):
            self._maintenance_last_routes = await self._probe_adapters()
            return self._maintenance_last_routes

    async def _probe_adapters(self) -> list[dict[str, Any]]:
        results = []
        for name, adapter in self.adapters.items():
            try:
                p = await adapter.probe()
                self._adapter_capabilities[name] = p.capabilities
                results.append({
                    "provider": p.provider,
                    "version": p.version,
                    "status": p.status,
                    "capabilities": [
                        *(cap for cap in p.capabilities if cap != PLAN_V1),
                        "project-permissions",
                        *([PLAN_V1] if name == "hermes" and p.provider == "hermes" and p.status == "ready"
                           and await self.workspace_planner.available() else []),
                        *([WORKTREE_V1, DISPATCH_V2] if self.config.orch_dispatch_enabled and self._supports_orch_worktree(name) else []),
                        *([CONTROL_V1, ATTACH_V1, PRIVATE_OUTPUT_V1] if self.config.orch_dispatch_enabled and self._supports_orch_worktree(name)
                           and self._session_event_log is not None else []),
                        *(["deny-requests", "auto-approve"] if "approval" in p.capabilities else []),
                        *([HERMES_MEDIA_CAPABILITY] if isinstance(adapter, HermesAdapter)
                           and self.config.hermes_media and os.open in os.supports_dir_fd else []),
                    ],
                })
            except Exception:
                results.append({"provider": name, "version": "", "status": "error", "capabilities": []})
        return results

    def build_transfer_endpoints(self) -> list[dict[str, Any]]:
        if not self.config.direct.enabled or (self._maintenance and self._maintenance.held()):
            return []
        eps: list[dict[str, Any]] = []
        for idx, url in enumerate(self.config.direct.advertise_urls):
            eps.append({"kind": "lan", "url": url.rstrip("/"), "priority": 5 + idx, "label": "Configured Direct"})
        for lan in detect_lan_urls(self.config.direct.port):
            eps.append({"kind": "lan", "url": lan, "priority": 15, "label": "LAN Direct"})
        return eps

    async def build_hello(self) -> dict[str, Any]:
        sys_map = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}
        return {
            "hostname": socket.gethostname(),
            "platform": sys_map.get(py_platform.system(), "linux"),
            "allowedRoots": [str(r) for r in self.config.allowed_roots],
            "adapters": await self.probe_adapters(),
            "transferEndpoints": self.build_transfer_endpoints(),
        }

    async def _send_ws(
        self, ws: Any, frame: dict[str, Any], *, prompt: PromptEvents | None = None, forward: bool = True,
        stream: SessionStream | None = None, provider: str | None = None, context_read_started_at: float | None = None,
    ) -> None:
        async with self._send_lock:
            if provider is not None:
                frame = {"provider": provider, **frame}
            if (frame.get("type") in ("ExternalRunStarted", "ExternalRunLinked") and self._session_event_log is not None
                    and (process_id := frame.get("causedByProcessId"))):
                episode = await asyncio.to_thread(
                    self._session_event_log.store.background_episode, frame["sessionId"], process_id,
                )
                if episode:
                    frame = {**frame, "episodeId": episode}
            compaction = self._observe_compaction_usage(frame, context_read_started_at=context_read_started_at)
            events = (frame, compaction) if compaction is not None else (frame,)
            if self._session_event_log is not None:
                for event in events:
                    ended = await asyncio.to_thread(self._session_event_log.record, event, prompt)
                    if ended and self._core_ingest is not None:
                        self._core_ingest.notify(event["sessionId"])
                    if ended and self.config.orch_dispatch_enabled:
                        self._orch_dispatcher.turn_ended(event, prompt, self._session_event_log.store.path)
            elif self.config.orch_dispatch_enabled:
                self._orch_dispatcher.observe_unrecorded(frame)
            if compaction is not None and not compaction["systemEvent"]["detail"].get("inferred"):
                self._compaction_usage[compaction["provider"], compaction["sessionId"]].authoritative_compaction = compaction
            if not forward:
                return
            for event in events:
                if stream is not None:
                    sequence = None
                    sid = event.get("sessionId")
                    if self._session_event_log is not None and isinstance(sid, str) and sid:
                        sequence = await asyncio.to_thread(
                            self._session_event_log.store.next_stream_seq, sid, stream.epoch, stream.sequence,
                        )
                    event = stream.append(event, sequence=sequence)
                sequence = event.get("seq")
                audit_event(
                    "node",
                    session_id=event.get("sessionId"),
                    run_id=event.get("runId"),
                    stream_id=event.get("streamId"),
                    seq=sequence if sequence is not None else event.get("sequence"),
                    event_type=event.get("type"),
                    call_id=event.get("callId"),
                )
                await ws.send(json.dumps(event, ensure_ascii=False))

    def _observe_compaction_usage(
        self, frame: dict[str, Any], *, context_read_started_at: float | None = None,
    ) -> dict[str, Any] | None:
        kind, provider, sid = (frame.get(field) for field in ("type", "provider", "sessionId"))
        if (not isinstance(provider, str) or not isinstance(sid, str) or not provider or not sid
                or kind not in ("Accepted", "ContextUsage", "ContextSnapshot", "SessionCompacted")):
            return None
        key = (provider, sid)
        state = self._compaction_usage.setdefault(key, CompactionUsage())
        now = time.monotonic()
        run_id = frame.get("runId")
        latest = state.authoritative_compaction
        if kind == "SessionCompacted":
            event = frame.get("systemEvent") or {}
            detail = event.get("detail") or {}
            message_id = frame.get("messageId")
            if (event.get("kind") == "compacted" and not detail.get("inferred")
                    and isinstance(message_id, str) and message_id):
                state.authoritative_run_id = run_id or state.run_id
                if latest is not None and latest["messageId"] == message_id:
                    previous = latest["systemEvent"]
                    state.authoritative_compaction = {
                        **latest, "systemEvent": {**previous, "detail": {**previous["detail"], **detail}},
                    }
                else:
                    state.last_authoritative_at = now
                    state.authoritative_compaction = {
                        "type": kind, "provider": provider, "sessionId": sid, "messageId": message_id,
                        "supported": True, "systemEvent": {**event, "detail": dict(detail)},
                        **({"runId": run_id} if run_id else {}),
                    }
            return None
        if kind == "Accepted" and run_id and run_id != state.run_id:
            state.run_id = run_id
            state.turns_seen += 1
            if latest is not None and latest.get("runId") != run_id:
                state.last_authoritative_at = None

        usage = frame.get("contextUsage")
        usage = usage if isinstance(usage, dict) else {}
        curr_used = usage.get("usedTokens")
        curr_capacity = usage.get("capacityTokens")
        backfill = None
        if (kind in ("ContextUsage", "ContextSnapshot") and latest is not None
                and (kind == "ContextSnapshot" and run_id is None or run_id == latest.get("runId"))
                and state.last_authoritative_at is not None and now - state.last_authoritative_at <= 30
                and (context_read_started_at is None or context_read_started_at >= state.last_authoritative_at)
                and type(curr_used) is int and curr_used >= 0):
            event = latest["systemEvent"]
            detail = event["detail"]
            if detail.get("afterTokens") is None and curr_used != detail.get("beforeTokens"):
                detail = {**detail, "afterTokens": curr_used}
                if type(curr_capacity) is int and curr_capacity > 0:
                    detail["capacityTokens"] = curr_capacity
                backfill = {**latest, "systemEvent": {**event, "detail": detail}}
        if kind == "ContextSnapshot" or (kind == "ContextUsage" and run_id and state.run_id and run_id != state.run_id):
            return backfill

        model = usage.get("model") or frame.get("currentModel")
        if isinstance(model, str) and model and model != state.model:
            state.last_model_change_at = now
            state.model = model
            state.prev_used = None
        if kind != "ContextUsage" or type(curr_used) is not int or curr_used < 0:
            return None
        curr_estimated = usage.get("estimated", usage.get("source") == "estimated")
        prev_used = state.prev_used
        same_context = (state.prev_model == state.model and state.prev_capacity == curr_capacity
                        and state.prev_estimated == curr_estimated)
        state.prev_used, state.prev_capacity = curr_used, curr_capacity
        state.prev_model, state.prev_estimated = state.model, curr_estimated
        if backfill is not None:
            return backfill
        if (provider != "antigravity" or not run_id or run_id != state.run_id
                or state.turns_seen < 2 or prev_used is None or prev_used < 24_000
                or not same_context or key in self._compacting_sessions
                or now - state.last_manual_compact_at < 15
                or state.authoritative_run_id == run_id or state.inferred_run_id == run_id):
            return None
        delta = prev_used - curr_used
        if delta < 16_000 or delta / prev_used < 0.30:
            return None
        state.inferred_run_id = run_id
        row = compaction_record(f"turn-{run_id}")
        detail = row["systemEvents"][0]["detail"]
        detail.update(beforeTokens=prev_used, afterTokens=curr_used, inferred=True)
        if curr_capacity:
            detail["capacityTokens"] = curr_capacity
        return {**compaction_frame(row), "provider": provider, "sessionId": sid, "runId": run_id}

    def _claim_prompt_command(self, command_id: str) -> bool:
        self._command_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._command_db)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS chat_commands (
                scope TEXT NOT NULL, command_hash TEXT NOT NULL, created_at INTEGER NOT NULL,
                PRIMARY KEY (scope, command_hash)
            )""")
            receipt = sha256(command_id.encode()).hexdigest()
            inserted = db.execute("INSERT OR IGNORE INTO chat_commands VALUES (?, ?, unixepoch())", (self._command_scope, receipt))
            db.execute("""DELETE FROM chat_commands WHERE rowid IN (
                SELECT rowid FROM chat_commands ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 16384
            )""")
            return inserted.rowcount == 1

    def _release_prompt_command(self, command_id: str) -> None:
        receipt = sha256(command_id.encode()).hexdigest()
        try:
            with closing(sqlite3.connect(self._command_db)) as db, db:
                db.execute(
                    "DELETE FROM chat_commands WHERE scope = ? AND command_hash = ?",
                    (self._command_scope, receipt),
                )
        except sqlite3.Error:
            _LOG.warning("Could not release prompt command receipt", exc_info=True)

    async def _request_approval(
        self,
        ws: Any,
        *,
        provider: str,
        session_id: str,
        call_id: str,
        command: str,
        risk: str,
    ) -> str:
        session = (provider, session_id)
        if risk != "high" and command and command in self._session_allowed_commands.get(session, ()):
            return "allow_once"
        if risk != "high" and self._is_command_trusted(command):
            return "allow_once"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_approvals[call_id] = fut
        self._pending_approval_cmds[call_id] = command
        stream = self._session_streams.get((provider, session_id))
        event = {
            "type": "PermissionRequest", "provider": provider, "sessionId": session_id,
            "callId": call_id, "command": command, "risk": risk,
            **({"runId": stream.run_id} if stream and stream.run_id else {}),
        }
        self._pending_approval_events[call_id] = event
        try:
            await self._send_ws(ws, event)
            decision = await asyncio.wait_for(fut, timeout=300.0)
        except asyncio.TimeoutError:
            decision = "deny"
        finally:
            self._pending_approvals.pop(call_id, None)
            self._pending_approval_cmds.pop(call_id, None)
            self._pending_approval_events.pop(call_id, None)
        if self._session_event_log is not None:
            await self._send_ws(ws, {**event, "type": "ApprovalResolved", "decision": decision}, forward=False)
        if decision == "allow_session":
            if risk != "high" and command:
                allowed = self._session_allowed_commands.setdefault(session, set())
                if len(allowed) < 100:
                    allowed.add(command)
            return "allow_once"
        return decision

    def _track_pending_form(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type not in ("FormRequest", "FormResolved"):
            return
        session_id, form_id = event.get("sessionId"), event.get("formId")
        if not session_id or not form_id:
            return
        key = (event["provider"], session_id, form_id)
        if event_type == "FormRequest":
            self._pending_form_events[key] = event
        else:
            self._pending_form_events.pop(key, None)

    def _build_run_callbacks(
        self,
        ws: Any,
        *,
        provider: str,
        options: dict[str, Any],
    ) -> tuple[EventEmitter, ApprovalCallback]:
        async def on_event(evt: dict[str, Any]) -> None:
            event = {"provider": provider, **evt}
            self._track_pending_form(event)
            await self._send_ws(ws, event)

        async def on_approval(s_id: str, call_id: str, command: str, risk: str) -> str:
            if options.get("denyRequests") or options.get("readOnly"):
                return "deny"
            if options.get("autoApprove") and risk != "high":
                return "allow_once"
            return await self._request_approval(
                ws, provider=provider, session_id=s_id, call_id=call_id, command=command, risk=risk
            )

        return on_event, on_approval

    async def _materialize_attachments(
        self,
        provider: str,
        session_id: str,
        attachments: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        """将前端上传并传入的 E2EE ArtifactRef 附件解密落盘至当前会话允许工作区下的 `.studiolo-inbox/`。"""
        if not attachments:
            return None
        base_dir = self._session_cwds.get((provider, session_id)) or self.config.allowed_roots[0]
        safe_base = ensure_allowed_path(base_dir, self.config.allowed_roots)
        inbox_dir = safe_base / ".studiolo-inbox"

        out: list[dict[str, Any]] = []
        for idx, raw in enumerate(attachments):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            artifact_id = str(item.get("artifactId") or "")
            key_b64 = str(item.get("keyB64") or "")
            if artifact_id and key_b64:
                raw_name = Path(str(item.get("fileName") or f"attachment-{idx}")).name
                safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]", "_", raw_name) or f"attachment-{idx}"
                prefix = re.sub(r"[^A-Za-z0-9_-]", "", artifact_id)[:8] or str(idx)
                dest = inbox_dir / f"{prefix}-{safe_name}"
                local_path = await download_and_decrypt_artifact(
                    core_url=self.config.core_url,
                    node_token=self.config.node_token,
                    artifact_ref=item,
                    destination=dest,
                    allowed_roots=self.config.allowed_roots,
                )
                item["localPath"] = str(local_path)
            out.append(item)
        return out or None

    async def publish_session_artifact(
        self,
        ws: Any,
        *,
        provider: str,
        session_id: str,
        file_path: Path,
        mime: str = "application/octet-stream",
        run_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """将节点工作区产物分块 AES-256-GCM 加密发布，并向控制台推送 `ArtifactOffered` 事件。"""
        key = generate_file_key()
        artifact_ref = await publish_file_artifact(
            core_url=self.config.core_url,
            node_token=self.config.node_token,
            file_path=file_path,
            allowed_roots=self.config.allowed_roots,
            key=key,
            mime=mime,
            direct_store=self.direct_store,
        )
        evt: dict[str, Any] = {
            "type": "ArtifactOffered",
            "provider": provider,
            "sessionId": session_id,
            "artifact": artifact_ref,
        }
        if run_id:
            evt["runId"] = run_id
        if request_id:
            evt["requestId"] = request_id
        await self._send_ws(ws, evt)
        return artifact_ref

    def _enrich_background_history(self, session_id: str, history: list[dict[str, Any]]) -> None:
        if self._session_event_log is None:
            return
        store = self._session_event_log.store
        last_response: dict[str, dict[str, Any]] = {}
        last_origin: dict[str, str] = {}
        active_episodes: dict[str, dict[str, Any]] = {}
        for row in history:
            if row.get("role") != "assistant" or not (episode := row.get("episodeId")):
                continue
            if process := row.get("causedByProcessId"):
                last_response[process] = row
            else:
                active_episodes[episode] = row
                for tool in row.get("toolCalls", []):
                    if process := tool.get("processId"):
                        last_origin[episode] = process
        for episode, process in last_origin.items():
            if (duration := store.background_duration(session_id, process, resumed=False)) is not None:
                active_episodes[episode]["durationMs"] = duration
        for process, row in last_response.items():
            if (duration := store.background_duration(session_id, process, resumed=True)) is not None:
                row["durationMs"] = duration

    async def _read_session_replay(self, frame: dict[str, Any]) -> dict[str, Any]:
        log = self._session_event_log
        if log is None:
            return {"code": "unsupported", "source": "node"}

        cmd = frame["type"]
        is_snapshot = cmd == "session.snapshot"
        is_older = cmd == "session.older"
        session_id = frame.get("sessionId") if "sessionId" in frame else frame.get("session_id")
        provider = frame.get("provider") if (is_snapshot or is_older) else None
        if not isinstance(session_id, str) or not session_id.strip():
            return {"code": "invalid_params", "source": "node"}
        if provider is not None and (not isinstance(provider, str) or not provider.strip()):
            return {"code": "invalid_params", "source": "node"}
        epoch, last_seq, limit = None, 0, 500
        before_cursor: str | None = None
        older_limit: int | None = None
        if is_snapshot:
            epoch = frame.get("epoch")
            if epoch is not None and (not isinstance(epoch, str) or not epoch.strip()):
                return {"code": "invalid_params", "source": "node"}
        elif is_older:
            raw_cursor = frame.get("beforeCursor") if "beforeCursor" in frame else frame.get("before_cursor")
            if not isinstance(raw_cursor, str) or not raw_cursor.strip():
                return {"code": "invalid_params", "source": "node"}
            before_cursor = raw_cursor
            raw_limit = frame.get("limit")
            if raw_limit is not None:
                if type(raw_limit) is not int or not 0 < raw_limit <= MAX_SESSION_SEQ:
                    return {"code": "invalid_params", "source": "node"}
                older_limit = min(raw_limit, MAX_WINDOW_LIMIT)
        else:
            epoch, last_seq, limit = frame.get("epoch"), frame.get("lastSeq"), frame.get("limit", 500)
            if (not isinstance(epoch, str) or not epoch.strip()
                    or type(last_seq) is not int or not 0 <= last_seq <= MAX_SESSION_SEQ
                    or type(limit) is not int or not 0 < limit <= MAX_SESSION_SEQ):
                return {"code": "invalid_params", "source": "node"}

        node_epoch = await asyncio.to_thread(log.store.epoch)
        hermes = self.adapters.get("hermes")
        recorded_epoch = None
        if provider is None or (is_snapshot and epoch is None):
            owner = await asyncio.to_thread(log.store.session_owner, session_id, epoch or node_epoch)
            if owner is not None:
                recorded_epoch, recorded_provider = owner
                if provider is None:
                    provider = recorded_provider
            elif provider is None:
                provider = next((p for p, sid in self._session_cwds if sid == session_id), None)
            if provider is None and epoch != node_epoch and isinstance(hermes, HermesWsAdapter):
                # An unrecorded Hermes session may have been opened by another gateway client.
                provider = "hermes"

        result = {"sessionId": session_id, "source": "node"}
        if provider == "hermes" and isinstance(hermes, HermesWsAdapter) and (not is_snapshot or epoch is None):
            try:
                async with asyncio.timeout(40):
                    compactions = (await asyncio.to_thread(log.store.recorded_compactions, session_id, provider)
                                   if epoch is None else None)
                    replay = await hermes.read_session_replay(
                        session_id,
                        epoch=epoch,
                        last_seq=last_seq,
                        limit=limit,
                        before_cursor=before_cursor,
                        page_limit=older_limit,
                        compactions=compactions,
                    )
            except ResumeTimeoutError as exc:
                return {**result, "source": "gateway", "code": exc.code, "error": str(exc)}
            except PathOutsideAllowedRootsError:
                return {**result, "source": "gateway", "code": "path_not_allowed"}
            except (OSError, TimeoutError, websockets.WebSocketException, JsonRpcError):
                return {**result, "source": "gateway", "code": "gateway_replay_error"}
            except (KeyError, TypeError, ValueError):
                _LOG.exception("Invalid Hermes session replay response")
                return {**result, "source": "gateway", "code": "gateway_replay_error"}
            if replay is not None:
                return replay

        if is_snapshot or is_older:
            snapshot_epoch = (epoch or recorded_epoch or node_epoch) if is_snapshot else node_epoch
            max_messages = DEFAULT_WINDOW_MESSAGES if older_limit is None else older_limit
            max_turns = DEFAULT_WINDOW_TURNS if max_messages <= DEFAULT_WINDOW_MESSAGES else max_messages

            def read_window(window_epoch: str):
                return window_snapshot(
                    log.store.snapshot(session_id, window_epoch),
                    before_cursor=before_cursor,
                    max_turns=max_turns,
                    max_messages=max_messages,
                )

            sliced = await asyncio.to_thread(read_window, snapshot_epoch)
            if is_older and sliced is None:
                if recorded_epoch is None:
                    owner = await asyncio.to_thread(log.store.session_owner, session_id, node_epoch)
                    if owner is not None:
                        recorded_epoch, _ = owner
                if recorded_epoch is not None:
                    snapshot_epoch = recorded_epoch
                    sliced = await asyncio.to_thread(read_window, snapshot_epoch)
            if sliced is None:
                return {**result, "code": "invalid_cursor", "error": "Cursor not found"}
            windowed, has_more_before, next_cursor = sliced
            adapter = self.adapters.get(provider)
            get_todo = getattr(adapter, "get_todo", None)
            todos = None
            if get_todo is not None:
                try:
                    todos = await asyncio.wait_for(get_todo(session_id=session_id), timeout=3)
                except Exception:
                    _LOG.debug("Todo snapshot unavailable for provider=%s", provider)
            key = (provider, session_id)
            return {
                **result,
                "epoch": snapshot_epoch,
                "lastSeq": windowed.lastSeq,
                "snapshot": asdict(windowed),
                "incomplete": provider == "hermes",
                "hasMoreBefore": has_more_before,
                "beforeCursor": next_cursor,
                "pendingForms": [event for (p, s, _), event in self._pending_form_events.items()
                                 if (p, s) == key],
                "pendingApprovals": [event for event in self._pending_approval_events.values()
                                     if (event["provider"], event["sessionId"]) == key],
                "todos": todos or [],
            }
        if epoch not in (node_epoch, recorded_epoch):
            # Neither an unknown epoch nor a gateway cursor belongs to this node log.
            return {**result, "epoch": node_epoch, "events": [], "hasMore": False, "snapshotRequired": True}
        events = await asyncio.to_thread(log.store.events_since, session_id, epoch, last_seq, min(limit + 1, MAX_SESSION_SEQ))
        return {**result, "epoch": epoch, "events": events[:limit], "hasMore": len(events) > limit}

    async def _read_session_list(self, frame: dict[str, Any]) -> dict[str, Any]:
        session_id = frame.get("session_id")
        provider = frame.get("provider")
        if (not isinstance(session_id, str) or not session_id.strip()
                or (provider is not None and (not isinstance(provider, str) or not provider.strip()))):
            return {"ok": False, "code": "invalid_params", "error": "Invalid session ID or provider"}
        if provider is None:
            provider = next((p for p, sid in self._session_cwds if sid == session_id), "hermes")
        adapter = self.adapters.get(provider)
        if not isinstance(adapter, HermesWsAdapter):
            return {"unsupported": True}

        read = adapter.processes if frame["type"] == "session.processes" else adapter.subagents
        try:
            result = await read(session_id)
        except ProviderError as exc:
            return {"ok": False, "code": exc.code, "error": str(exc)}
        return {**result, "provider": "hermes"}

    async def _emit_workspace_terminal(self, event: dict[str, Any]) -> None:
        connection = self.workspace_terminal_control.connection
        if connection is not None:
            # This is an ephemeral, owner-only stream, never a session event,
            # chat-ingest record, tool log, or resumable replay.
            async with self._send_lock:
                if self.workspace_terminal_control.connection is connection:
                    with suppress(OSError, websockets.ConnectionClosed):
                        await connection[0].send(json.dumps(event, ensure_ascii=False))

    async def handle_command(
        self, ws: Any, frame: dict[str, Any], *, node_id: str | None = None, _orch_prompt: bool = False,
    ) -> None:
        fence = self._maintenance
        if fence is None:
            return await self._handle_admitted(ws, frame, node_id=node_id, _orch_prompt=_orch_prompt)
        if fence.held() and not self._maintenance_continuation(frame, _orch_prompt):
            return await self._maintenance_reply(ws, frame, node_id)
        # No await between testing the fence and reserving this command; the
        # acknowledgment publisher runs on this same event loop.
        with fence.work(latch_on_cancel=True):
            provider = str(frame.get('provider') or 'mock')
            if type(self.adapters.get(provider)) in (HermesAdapter, CodexAdapter, AntigravityAdapter):
                self._maintenance_used_stdio.add(provider)
            dispatch = frame.get('type') == 'orch.dispatch'
            if dispatch:
                self._maintenance_dispatch_tasks.add(asyncio.current_task())
            try:
                await self._handle_admitted(ws, frame, node_id=node_id, _orch_prompt=_orch_prompt)
            finally:
                if dispatch:
                    self._maintenance_dispatch_tasks.discard(asyncio.current_task())

    async def _handle_admitted(
        self, ws: Any, frame: dict[str, Any], *, node_id: str | None = None, _orch_prompt: bool = False,
    ) -> None:
        cmd = str(frame.get("type") or "")
        if cmd == "workspace.plan_draft":
            # Internal, authenticated Core channel only. Never relay to client sockets or the chat event log.
            rpc_id = frame.get("_rpcId")
            if (not self._planner_connection or self._planner_connection[0] is not ws
                    or self._planner_connection[1] != node_id or not planner_uuid(rpc_id)
                    or "_clientConnId" in frame or "requestId" in frame):
                return
            result = await self.workspace_planner.draft(frame, node_id)
            async with self._send_lock:
                if self._planner_connection and self._planner_connection[0] is ws:
                    await ws.send(json.dumps({"type": PLAN_RESULT, "_rpcId": rpc_id, "result": result}, ensure_ascii=False))
            return
        if ws is not None and cmd not in ("orch.session.read", "workspace.control.probe", "workspace.control.action"):
            self._ws = ws
        req_id = frame.get("requestId")
        client_conn_id = frame.get("_clientConnId")
        provider = str(frame.get("provider") or "mock")
        adapter = self.adapters.get(provider)

        async def send_back(payload: dict[str, Any], *, context_read_started_at: float | None = None) -> None:
            if client_conn_id and "_clientConnId" not in payload:
                payload["_clientConnId"] = client_conn_id
            if req_id and "requestId" not in payload:
                payload["requestId"] = req_id
            await self._send_ws(ws, payload, context_read_started_at=context_read_started_at)

        if cmd in ("workspace.control.probe", "workspace.control.action"):
            rpc_id = frame.get("_rpcId")
            if isinstance(rpc_id, str) and rpc_id:
                result = await self.workspace_terminal_control.handle(ws, frame, node_id)
                await send_back({"type": "WorkspaceControlResult", "_rpcId": rpc_id, "result": result})
            return

        if cmd == "orch.session.read":
            rpc_id, log = frame.get("_rpcId"), self._session_event_log
            if not isinstance(rpc_id, str) or not rpc_id:
                return
            result = {"ok": False, "code": "unsupported"}
            if node_id and log is not None:
                try:
                    result = await asyncio.to_thread(self._orch_dispatcher.read_workspace_session, frame, node_id,
                                                     log.store.path)
                except (OSError, sqlite3.Error, ValueError):
                    _LOG.warning("Could not read the registered workspace session")
                    result = {"ok": False, "code": "workspace_session_unavailable"}
            await send_back({"type": "SessionReplayResult", "_rpcId": rpc_id, "result": result})
            return

        if cmd in ("session.snapshot", "session.events.since", "session.older"):
            rpc_id = frame.get("_rpcId")
            if not isinstance(rpc_id, str) or not rpc_id:
                return
            try:
                result = await self._read_session_replay(frame)
            except (OSError, sqlite3.Error, ValueError):
                _LOG.exception("Cannot read node session event log")
                result = {"code": "node_execution_error", "source": "node"}
            await send_back({"type": "SessionReplayResult", "_rpcId": rpc_id, "result": result})
            return

        elif cmd == "orch.dispatch":
            # Keep the original call signature for old-Core dispatches.
            result = await (self._orch_dispatcher.handle(frame, node_id=node_id)
                            if frame.get("isolation") == "worktree" else self._orch_dispatcher.handle(frame))
            await send_back({
                "type": "OrchDispatchResult", "requestId": req_id, "_rpcId": frame.get("_rpcId"), **result,
            })
            if result["ok"] and "operationId" in result:
                start = await self._orch_dispatcher.authorize_fenced_start(frame["dispatchId"], result["deliveryFence"])
                if start is not None:
                    await start(ws, frame["dispatchId"])
            elif result["ok"] and (start := self._orch_dispatcher.take_prompt(frame["dispatchId"])) is not None:
                if await self._orch_dispatcher.authorize_start(frame["dispatchId"]):
                    await start(ws, frame["dispatchId"])
            return

        elif cmd in ("session.processes", "session.subagents"):
            rpc_id = frame.get("_rpcId")
            if not isinstance(rpc_id, str) or not rpc_id:
                return
            result = await self._read_session_list(frame)
            await send_back({"type": "SessionReplayResult", "_rpcId": rpc_id, "result": result})
            return

        if cmd == "hermes.media.relay":
            rpc_id = frame.get("_rpcId")
            if not isinstance(rpc_id, str) or not isinstance(adapter, HermesAdapter):
                return
            sid = frame.get("sessionId")
            history = adapter.live_attachment_history(sid) if isinstance(sid, str) else []
            result = {"type": "HermesMediaResult", "_rpcId": rpc_id, "sessionId": sid}
            try:
                result.update(await relay_hermes_attachment(
                    self.config, frame, node_id, history,
                    written_paths=adapter.attachment_writes(sid) if isinstance(sid, str) else frozenset(),
                    restore_written_paths=adapter.restore_attachment_writes if isinstance(adapter, HermesWsAdapter) else None,
                    publisher=self._alist_publisher,
                    publish_cache=self._alist_cache,
                ), ok=True)
            except MediaError as exc:
                result.update(ok=False, code=str(exc))
            await send_back(result)
            return

        if cmd == "session.active.list":
            hermes = self.adapters.get("hermes")
            probed_runs = set()
            if isinstance(hermes, HermesWsAdapter):
                probed_runs = {("hermes", sid) for sid in hermes.cached_running_sessions()}
            # 保留本地与外部缓存集合的并集，本地集合读取经 _session_busy 统一入口。
            local_runs = {key for key in self._active_runs if self._session_busy(key)}
            runs = []
            for key in local_runs | probed_runs:
                run_provider, sid = key
                stream = self._session_streams.get(key)
                if key in probed_runs or (stream and stream.run_id):
                    runs.append({
                        "provider": run_provider, "sessionId": sid, "runId": stream.run_id if stream else None,
                        **({"streamId": stream.stream_id, "lastSeq": stream.sequence} if stream else {}),
                    })
            await send_back({"type": "ActiveRunsSnapshot", "runs": runs})
            return

        if cmd in ("project.permissions.list", "project.permissions.set"):
            if cmd == "project.permissions.set":
                try:
                    mode = frame.get("mode")
                    if mode not in (*_PROJECT_PERMISSION_MODES, "inherit"):
                        raise ValueError("项目默认权限无效")
                    if not isinstance(frame.get("cwd"), str) or not frame["cwd"].strip():
                        raise ValueError("请选择项目目录")
                    directory = ensure_allowed_path(frame["cwd"], self.config.allowed_roots)
                    if not directory.is_dir():
                        raise ValueError("项目目录不存在")
                    self._set_project_permission(directory, mode)
                except (ValueError, OSError, PathOutsideAllowedRootsError) as err:
                    await send_back({"type": "Failed", "code": "project_permission_error", "message": str(err)})
                    return
            await send_back({
                "type": "ProjectPermissionsSnapshot",
                "projectPermissions": [{"cwd": str(path), "mode": mode} for path, mode in self._project_permissions.items()],
            })
            return

        if cmd == "permission.respond":
            call_id = str(frame.get("callId") or "")
            fut = self._pending_approvals.get(call_id)
            if not fut or fut.done():
                return
            decision = str(frame.get("decision") or "deny")
            if decision == "allow_trust":
                raw_pat = str(frame.get("trustPattern") or "") or self._derive_trust_prefix(
                    self._pending_approval_cmds.get(call_id, "")
                )
                clean_pat = " ".join(raw_pat.strip().split())
                approval = self._pending_approval_events.get(call_id, {})
                if approval.get("risk") != "high" and clean_pat and not any(tok in clean_pat for tok in ("&&", "||", ";", "|", "$(", "`", "\n", "\r", ">", "<")):
                    if clean_pat not in self._trust_patterns:
                        self._trust_patterns = [*self._trust_patterns, clean_pat][-100:]
                        self._save_trust_patterns()
                        await self._send_ws(ws, {"type": "TrustPolicySnapshot", "patterns": list(self._trust_patterns)})
                decision = "allow_once"
            elif decision not in ("allow_once", "allow_session", "deny"):
                decision = "deny"
            if not fut.done():
                fut.set_result(decision)
            return

        if cmd == "trust.list":
            await send_back({"type": "TrustPolicySnapshot", "patterns": list(self._trust_patterns)})
            return
        if cmd == "trust.add":
            pat = " ".join(str(frame.get("pattern") or "").strip().split())
            if not pat or any(tok in pat for tok in ("&&", "||", ";", "|", "$(", "`", "\n", "\r", ">", "<")):
                await send_back({"type": "Failed", "code": "invalid_trust_pattern", "message": "安全策略不允许包含管道或连接符的白名单前缀"})
                return
            if pat not in self._trust_patterns:
                self._trust_patterns = [*self._trust_patterns, pat][-100:]
                self._save_trust_patterns()
            await self._send_ws(ws, {"type": "TrustPolicySnapshot", "patterns": list(self._trust_patterns)})
            return
        if cmd == "trust.remove":
            pat = " ".join(str(frame.get("pattern") or "").strip().split())
            self._trust_patterns = [p for p in self._trust_patterns if p != pat]
            self._save_trust_patterns()
            await self._send_ws(ws, {"type": "TrustPolicySnapshot", "patterns": list(self._trust_patterns)})
            return

        if cmd == "subscription.quota.read":
            rpc_id = frame.get("_rpcId")
            if not isinstance(rpc_id, str) or not rpc_id:
                return
            refresh = getattr(adapter, "refresh_subscription_quota", None) if frame.get("refresh") is True else None
            if refresh is not None:
                result = await refresh()
            else:
                result = await adapter.read_subscription_quota() if adapter is not None else {"status": "unsupported"}
            await send_back({"type": "SubscriptionQuotaResult", "_rpcId": rpc_id, **result})
            return

        if cmd.startswith("cron."):
            rpc_id = str(frame.get("_rpcId") or "").strip()

            async def reply_cron(payload: dict[str, Any]) -> None:
                await send_back({"type": "CronRpcResult", "_rpcId": rpc_id, "provider": provider, **payload})

            if adapter is None:
                await reply_cron({"ok": False, "code": "provider_unavailable", "error": f"Provider {provider} not enabled on node"})
                return
            caps = adapter.cron_capabilities()
            if not caps.get("supported"):
                await reply_cron(
                    {
                        "ok": False,
                        "code": "cron_unsupported",
                        "capabilities": caps,
                        "error": f"{provider} cron gateway is not configured on this node",
                    }
                )
                return
            try:
                profile = str(frame.get("ownerProfile") or "").strip() or None
                if cmd == "cron.list":
                    jobs = await adapter.cron_list(profile=profile)
                    await reply_cron({"ok": True, "capabilities": caps, "jobs": jobs})
                elif cmd == "cron.create":
                    job = await adapter.cron_create(dict(frame.get("payload") or {}))
                    await reply_cron({"ok": True, "capabilities": caps, "job": job})
                elif cmd == "cron.update":
                    job = await adapter.cron_update(
                        native_job_id=str(frame.get("nativeJobId") or ""),
                        payload=dict(frame.get("payload") or {}),
                    )
                    await reply_cron({"ok": True, "capabilities": caps, "job": job})
                elif cmd == "cron.delete":
                    await adapter.cron_delete(
                        native_job_id=str(frame.get("nativeJobId") or ""),
                        profile=profile,
                    )
                    await reply_cron({"ok": True, "capabilities": caps, "deleted": True})
                elif cmd == "cron.pause":
                    job = await adapter.cron_pause(
                        native_job_id=str(frame.get("nativeJobId") or ""),
                        paused=bool(frame.get("paused", True)),
                        profile=profile,
                    )
                    await reply_cron({"ok": True, "capabilities": caps, "job": job})
                elif cmd == "cron.run":
                    run = await adapter.cron_run_now(
                        native_job_id=str(frame.get("nativeJobId") or ""),
                        request_id=str(frame.get("requestId") or ""),
                        profile=profile,
                    )
                    await reply_cron({"ok": True, "capabilities": caps, "run": run})
                elif cmd == "cron.runs":
                    runs = await adapter.cron_list_runs(
                        native_job_id=str(frame.get("nativeJobId") or ""),
                        limit=int(frame.get("limit") or 20),
                        profile=profile,
                    )
                    await reply_cron({"ok": True, "capabilities": caps, "runs": runs})
                else:
                    await reply_cron({"ok": False, "code": "unsupported_cron_cmd", "error": f"Unknown cron command: {cmd}"})
            except Exception as err:
                await reply_cron({"ok": False, "code": "upstream_cron_error", "capabilities": caps, "error": str(err)})
            return

        if adapter is None and cmd != "prompt.steer":
            await send_back({"type": "Failed", "code": "provider_unavailable", "message": f"Provider {provider} not enabled on node"})
            return

        try:
            if cmd == "models.list":
                try:
                    models = await adapter.list_models()
                    await send_back({"type": "ModelsSnapshot", "provider": provider, "models": models})
                except Exception:
                    await send_back({"type": "ModelsSnapshot", "provider": provider, "models": [], "message": "节点无法读取模型列表"})
            elif cmd == "agents.list":
                agents = await adapter.list_agents()
                await send_back({"type": "AgentsSnapshot", "provider": provider, "agents": agents})
            elif cmd == "mcp.list":
                try:
                    servers = await adapter.list_mcp_servers()
                except Exception:
                    await send_back({"type": "McpSnapshot", "provider": provider, "servers": [], "message": "节点无法读取 MCP 服务状态"})
                else:
                    await send_back({"type": "McpSnapshot", "provider": provider, "servers": servers})
            elif cmd == "provider.skills.list":
                fn = getattr(adapter, "list_skills", None)
                if fn is None:
                    raise ValueError("当前适配器不支持原生 skills")
                skills = await fn()
                await send_back({"type": "ProviderSkillsSnapshot", "provider": provider, "skills": skills})
            elif cmd == "provider.config.read":
                fn = getattr(adapter, "read_config", None)
                if fn is None:
                    raise ValueError("当前适配器不支持原生 config")
                config = await fn()
                if config is None:
                    raise ValueError("上游未返回配置")
                await send_back({
                    "type": "ProviderConfigSnapshot",
                    "provider": provider,
                    "config": _redact_config(config),
                })
            elif cmd in _PROVIDER_READS:
                method, snapshot_type, field_name, label = _PROVIDER_READS[cmd]
                read = getattr(adapter, method, None)
                if read is None:
                    raise ValueError(f"当前适配器不支持{label}")
                try:
                    result = read() if cmd == "provider.service.status" else await read()
                except Exception:
                    # Upstream error text may contain credentials.
                    raise ValueError(f"上游读取{label}失败") from None
                if result is None:
                    raise ValueError(f"上游未返回{label}")
                await send_back({"type": snapshot_type, "provider": provider, field_name: result})
            elif cmd == "provider.metrics.snapshot":
                metrics = getattr(adapter, "metrics", None)
                if metrics is None:
                    raise ValueError("当前适配器没有指标")
                await send_back({"type": "ProviderMetricsSnapshot", "provider": provider, "metrics": metrics.snapshot()})
            elif cmd == "rules.list":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                rules = await asyncio.to_thread(load_workspace_rules, target_dir, self.config.allowed_roots)
                await send_back(
                    {
                        "type": "RulesSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        "rules": rules,
                    }
                )
            elif cmd == "file.read":
                sid = str(frame.get("sessionId") or "")
                rel_path = str(frame.get("path") or "").strip()
                if not rel_path:
                    raise ValueError("文件路径不能为空")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                file_data = await asyncio.to_thread(
                    read_workspace_file, target_dir, self.config.allowed_roots, rel_path
                )
                await send_back(
                    {
                        "type": "FileContentSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        **file_data,
                    }
                )
            elif cmd == "file.write":
                sid = str(frame.get("sessionId") or "")
                rel_path = str(frame.get("path") or "").strip()
                content = str(frame.get("content") or "")
                if not rel_path:
                    raise ValueError("文件路径不能为空")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                write_res = await asyncio.to_thread(
                    write_workspace_file, target_dir, self.config.allowed_roots, rel_path, content
                )
                await send_back(
                    {
                        "type": "FileWritten",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        **write_res,
                    }
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, target_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "file.blame":
                sid = str(frame.get("sessionId") or "")
                rel_path = str(frame.get("path") or "").strip()
                if not rel_path:
                    raise ValueError("文件路径不能为空")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                blame_data = await asyncio.to_thread(
                    get_file_git_blame, target_dir, self.config.allowed_roots, rel_path
                )
                await send_back(
                    {
                        "type": "FileBlameSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        **blame_data,
                    }
                )
            elif cmd == "skills.list":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                skills = await asyncio.to_thread(
                    discover_workspace_skills, target_dir, self.config.allowed_roots
                )
                await send_back(
                    {
                        "type": "SkillsSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        "skills": skills,
                    }
                )
            elif cmd == "workspace.open_external":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                rel_path = str(frame.get("path") or "")
                target_app = str(frame.get("target") or "editor")
                opened = await asyncio.to_thread(
                    open_workspace_external,
                    target_dir,
                    self.config.allowed_roots,
                    rel_path=rel_path,
                    target=target_app,
                )
                await send_back(
                    {
                        "type": "ExternalOpened",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        **opened,
                    }
                )
            elif cmd == "session.model.set":
                sid = frame.get("sessionId")
                model_id = frame.get("modelId")
                if not isinstance(sid, str) or not sid.strip() or not isinstance(model_id, str) or not model_id.strip():
                    raise ValueError("缺少会话 ID 或模型 ID")
                key = (provider, sid)
                if self._session_busy(key):
                    raise ValueError("当前会话忙碌，请稍后切换模型")
                fields = await adapter.set_session_model(session_id=sid, model_id=model_id)
                if fields is None:
                    raise ValueError("当前适配器不支持直接切换会话模型")
                # The confirmed model applies to every client viewing this session.
                await self._send_ws(ws, {"type": "ContextUsage", "provider": provider, "sessionId": sid,
                                         "requestId": req_id, **fields})
            elif cmd == "session.effort.set":
                sid = frame.get("sessionId")
                effort = frame.get("effort")
                if not isinstance(sid, str) or not sid.strip() or not isinstance(effort, str) or not effort.strip():
                    raise ValueError("缺少会话 ID 或思考强度")
                key = (provider, sid)
                if self._session_busy(key):
                    raise ValueError("当前会话忙碌，请稍后切换思考强度")
                capabilities = self._adapter_capabilities.get(provider)
                if getattr(adapter, "set_session_effort", None) is None or "session-effort" not in (
                    capabilities if capabilities is not None else (await adapter.probe()).capabilities
                ):
                    raise ValueError("当前适配器不支持直接切换思考强度")
                fields = await adapter.set_session_effort(session_id=sid, effort=effort.strip().lower())
                await self._send_ws(ws, {"type": "ContextUsage", "provider": provider, "sessionId": sid,
                                         "requestId": req_id, **fields})
            elif cmd == "session.subscribe":
                sid = str(frame.get("sessionId") or "")
                key = (provider, sid)
                is_active, turn_started_at = await self._session_running(adapter, key)
                # A local run can start while the probe is in flight.
                local_active = key in self._active_runs
                probed_running = is_active and not local_active
                raw_last_seq = frame.get("afterSequence", frame.get("lastSeq"))
                last_seq = raw_last_seq if type(raw_last_seq) is int and raw_last_seq > 0 else 0
                stream = self._session_streams.get(key)
                head = None
                if stream is None and sid:
                    head = await self._session_stream_head(sid)
                    stream = self._session_streams.get(key)
                run_id = stream.run_id if stream and is_active else None
                if stream is None and probed_running and isinstance(adapter, HermesWsAdapter):
                    run_id = self._external_run_ids.get(sid) or f"external-{int(turn_started_at or 0)}"
                if probed_running and not local_active and run_id and isinstance(adapter, HermesWsAdapter):
                    self._external_run_ids.setdefault(sid, run_id)
                    self._last_external_run_ids.setdefault(sid, run_id)
                current_stream_id, latest = None, 0
                if stream is not None:
                    current_stream_id, latest = stream.stream_id, stream.sequence
                elif head is not None and head[1]:
                    current_stream_id, latest = head
                stream_id = frame.get("streamId")
                generation_matches = stream_id in (None, current_stream_id)
                has_cursor = bool(last_seq or (stream_id and raw_last_seq == 0))
                incremental = has_cursor and generation_matches
                # An external turn doesn't start a new turn in the local stream.
                cursor = last_seq if incremental else stream.turn_start if stream and local_active else latest
                oldest = stream.events[0][1]["sequence"] if stream and stream.events else latest + 1
                snapshot_required = bool((has_cursor and not generation_matches) or cursor > latest or cursor < oldest - 1)
                buffered = [event for _, event in stream.events if event["sequence"] > cursor] if stream and not snapshot_required else []
                await send_back(
                    {
                        "type": "SessionStreamReplay",
                        "provider": provider,
                        "sessionId": sid,
                        "active": is_active,
                        "runId": run_id,
                        "incremental": incremental,
                        "lastSeq": latest,
                        "streamId": current_stream_id,
                        "snapshotRequired": snapshot_required,
                        "pendingApprovals": [event for event in self._pending_approval_events.values()
                                             if (event["provider"], event["sessionId"]) == key],
                        "pendingForms": [event for (p, s, _), event in self._pending_form_events.items()
                                         if (p, s) == key],
                        "events": buffered,
                        **getattr(adapter, "session_effort_fields", lambda _sid: {})(sid),
                        **getattr(adapter, "session_model_fields", lambda _sid: {})(sid),
                    }
                )
            elif cmd == "form.reply":
                sid = str(frame.get("sessionId") or "")
                form_id = str(frame.get("formId") or "")
                if not sid or not form_id:
                    raise ValueError("缺少表单 ID 或会话 ID")
                cancelled = bool(frame.get("cancelled", False))
                try:
                    reply_res = await adapter.reply_form(
                        session_id=sid,
                        form_id=form_id,
                        answer=frame.get("answer") if isinstance(frame.get("answer"), dict) else None,
                        cancel=cancelled,
                    )
                finally:
                    self._pending_form_events.pop((provider, sid, form_id), None)
                await self._send_ws(
                    ws,
                    {
                        "type": "FormResolved",
                        "provider": provider,
                        "sessionId": sid,
                        "formId": form_id,
                        "cancelled": cancelled,
                        **(reply_res or {}),
                    },
                )
            elif cmd == "sessions.list":
                items = await adapter.list_sessions(page=int(frame.get("page") or 1), limit=int(frame.get("limit") or 30))
                if frame.get("includeOrch") is not True:
                    items = [row for row in items if not str(row.get("title") or "").startswith("[orch:")]
                projects: dict[Path, dict[str, str]] = {}
                items = await asyncio.to_thread(lambda: [self._remember_session_checkout(provider, row, projects=projects) for row in items])
                await send_back({"type": "SessionsSnapshot", "provider": provider, "sessions": items})
            elif cmd == "session.open":
                cwd = str(frame.get("cwd") or self.config.allowed_roots[0])
                try:
                    meta = await adapter.open_session(
                        cwd=cwd,
                        session_id=frame.get("sessionId"),
                        use_worktree=bool(frame.get("useWorktree", False)),
                    )
                except PathOutsideAllowedRootsError:
                    if not frame.get("sessionId"):
                        raise
                    # 重开旧会话时 cwd 可能落在 allowedRoots 之外（历史遗留），
                    # 用默认根打开，避免整条会话直接打不开；文件工具仍受 roots 约束。
                    cwd = str(self.config.allowed_roots[0])
                    _LOG.info("session.open cwd adjusted to %s for %s", cwd, frame.get("sessionId"))
                    meta = await adapter.open_session(
                        cwd=cwd,
                        session_id=frame.get("sessionId"),
                        use_worktree=bool(frame.get("useWorktree", False)),
                    )
                meta = await asyncio.to_thread(self._remember_session_checkout, provider, meta, new=True)
                await send_back({"type": "SessionOpened", **meta})
            elif cmd == "session.fork":
                sid = str(frame.get("sessionId") or "")
                if not sid:
                    raise ValueError("缺少会话 ID")
                fork_fn = getattr(adapter, "fork_session", None)
                if fork_fn is None:
                    raise ValueError("当前适配器不支持原生 fork")
                fork_args = {"session_id": sid, "name": str(frame.get("title") or "") or None}
                if provider == "codex":
                    fork_args["last_turn_id"] = str(frame.get("lastTurnId") or "") or None
                elif provider == "opencode":
                    fork_args["message_id"] = str(frame.get("messageId") or "") or None
                meta = await fork_fn(**fork_args)
                if not meta:
                    raise ValueError("上游未接受 fork（可能版本不支持或会话不存在）")
                if meta.get("cwd"):
                    meta = await asyncio.to_thread(self._remember_session_checkout, provider, meta, new=True)
                await send_back({"type": "SessionForked", "provider": provider, "sourceSessionId": sid, **meta})
            elif cmd == "session.history":
                sid = str(frame.get("sessionId") or "")
                raw_limit = frame.get("limit")
                limit = (
                    min(MAX_WINDOW_LIMIT, max(1, int(raw_limit)))
                    if raw_limit is not None
                    else DEFAULT_WINDOW_MESSAGES
                )
                before = frame.get("beforeCursor")
                paginated = bool(frame.get("pagination"))
                # 历史窗口查询保持纯本地+缓存语义，不发异步 session_running 探针以免引入额外 RPC 延迟。
                key = (provider, sid)
                is_running = self._session_busy(key)
                stream = self._session_streams.get(key)
                running_run_id = stream.run_id if is_running and stream else None
                if not is_running and isinstance(adapter, HermesWsAdapter):
                    if sid in adapter._active:
                        is_running = True
                        running_run_id = adapter._active[sid].request_id
                    elif sid in adapter.cached_running_sessions():
                        is_running = True
                        running_run_id = self._external_run_ids.get(sid)

                effective_limit = limit if before else min(limit, DEFAULT_WINDOW_MESSAGES)
                fetch_limit = (
                    MAX_WINDOW_LIMIT
                    if (before or is_running)
                    else min(MAX_WINDOW_LIMIT, max(effective_limit + 1, DEFAULT_WINDOW_MESSAGES + 1))
                )
                source = await adapter.get_history(session_id=sid, limit=fetch_limit)
                if provider == "hermes" and any(row.get("episodeId") for row in source):
                    await asyncio.to_thread(self._enrich_background_history, sid, source)
                model_fields = getattr(adapter, "session_model_fields", lambda _sid: {})(sid)
                effort = getattr(adapter, "session_effort_fields", lambda _sid: {})(sid)
                if before:
                    end = resolve_before_cursor(source, str(before))
                    if end < 0:
                        await send_back({
                            "type": "SessionHistory", "provider": provider, "sessionId": sid,
                            "messages": [], "hasMoreBefore": False, "cursorExpired": True,
                            **({"beforeCursor": before} if paginated else {"beforeCursor": None}),
                            **effort, **model_fields,
                        })
                        return
                    page = window_messages(
                        source,
                        end_index=end,
                        max_turns=DEFAULT_WINDOW_TURNS if effective_limit <= DEFAULT_WINDOW_MESSAGES else effective_limit,
                        max_messages=effective_limit,
                        anchor_hash=True,
                    )
                else:
                    page = window_messages(
                        source,
                        max_turns=DEFAULT_WINDOW_TURNS,
                        max_messages=effective_limit,
                        running_turn_id=running_run_id,
                        include_last_turn_running=is_running and running_run_id is None,
                        anchor_hash=True,
                    )
                    if not is_running and len(source) == fetch_limit and fetch_limit < MAX_WINDOW_LIMIT and page.start_index == 0:
                        source = await adapter.get_history(session_id=sid, limit=MAX_WINDOW_LIMIT)
                        if provider == "hermes" and any(row.get("episodeId") for row in source):
                            await asyncio.to_thread(self._enrich_background_history, sid, source)
                        page = window_messages(
                            source,
                            max_turns=DEFAULT_WINDOW_TURNS,
                            max_messages=effective_limit,
                            running_turn_id=running_run_id,
                            include_last_turn_running=False,
                            anchor_hash=True,
                        )
                todos = None
                if not before and hasattr(adapter, "get_todo"):
                    try:
                        todos = await asyncio.wait_for(adapter.get_todo(session_id=sid), timeout=3)
                    except Exception:
                        _LOG.debug("Todo snapshot unavailable for provider=%s", provider)
                todo_fields = {"todos": todos} if todos is not None else {}
                if paginated:
                    await send_back({
                        "type": "SessionHistory", "provider": provider, "sessionId": sid,
                        "messages": page.messages,
                        "historyCursor": page.before_cursor,
                        "beforeCursor": before,
                        "hasMoreBefore": page.has_more_before,
                        **effort, **model_fields, **todo_fields,
                    })
                else:
                    await send_back({
                        "type": "SessionHistory", "provider": provider, "sessionId": sid,
                        "messages": page.messages,
                        "hasMoreBefore": page.has_more_before,
                        "beforeCursor": page.before_cursor,
                        **effort, **model_fields, **todo_fields,
                    })
            elif cmd == "session.context.read":
                sid = str(frame.get("sessionId") or "")
                read_started_at = time.monotonic()
                state = self._compaction_usage.get((provider, sid))
                run_id = (state.authoritative_compaction or {}).get("runId") if state else None
                try:
                    usage = await asyncio.wait_for(adapter.get_context_usage(session_id=sid), timeout=8)
                except Exception:
                    _LOG.debug("Context usage unavailable for provider=%s", provider, exc_info=False)
                    usage = None
                await send_back({
                    "type": "ContextSnapshot", "provider": provider, "sessionId": sid, "contextUsage": usage,
                    **({"runId": run_id} if run_id else {}),
                }, context_read_started_at=read_started_at)
            elif cmd == "files.list":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                query = str(frame.get("query") or "")
                limit = min(200, max(1, int(frame.get("limit") or 60)))
                files = await asyncio.to_thread(
                    list_workspace_files, target_dir, self.config.allowed_roots, query=query, limit=limit
                )
                await send_back(
                    {
                        "type": "FilesSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        "files": files,
                    }
                )
            elif cmd == "files.tree":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                rel_dir = str(frame.get("relDir") or "")
                tree_data = await asyncio.to_thread(
                    list_workspace_tree, target_dir, self.config.allowed_roots, rel_dir=rel_dir
                )
                await send_back(
                    {
                        "type": "FilesTreeSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        **tree_data,
                    }
                )
            elif cmd == "session.diff":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                cp_id = str(frame.get("checkpointId") or "")
                cp = self._checkpoints.get((provider, sid, cp_id)) if cp_id else None
                base_tree = cp["beforeTree"] if cp else None
                target_tree = cp["afterTree"] if cp else None
                if cp:
                    target_dir = ensure_allowed_path(cp["cwd"], self.config.allowed_roots)
                diff_data = await asyncio.to_thread(
                    get_workspace_diff,
                    target_dir,
                    self.config.allowed_roots,
                    base_tree=base_tree,
                    target_tree=target_tree,
                )
                await send_back(
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        **({"sessionId": sid} if sid else {}),
                        "cwd": str(target_dir),
                        "perTurn": bool(cp_id),
                        **diff_data,
                    }
                )
            elif cmd == "checkpoint.revert":
                sid = str(frame.get("sessionId") or "")
                cp_id = str(frame.get("checkpointId") or "")
                if not cp_id:
                    order = self._checkpoint_order.get((provider, sid), [])
                    cp_id = order[-1] if order else ""
                cp = self._checkpoints.get((provider, sid, cp_id)) if cp_id else None
                if cp is None:
                    raise ValueError("未找到可回滚的检查点（可能为非 Git 目录或本轮未产生文件修改）")
                cp_dir = ensure_allowed_path(cp["cwd"], self.config.allowed_roots)
                restored_files = await asyncio.to_thread(
                    restore_git_checkpoint, cp_dir, self.config.allowed_roots, str(cp["beforeTree"])
                )
                await send_back(
                    {
                        "type": "CheckpointReverted",
                        "provider": provider,
                        "sessionId": sid,
                        "checkpointId": cp["checkpointId"],
                        "restoredFiles": restored_files,
                    }
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, cp_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        "sessionId": sid,
                        "cwd": str(cp_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "files.revert":
                sid = str(frame.get("sessionId") or "")
                raw_paths = frame.get("paths")
                if not isinstance(raw_paths, list) or not raw_paths:
                    raise ValueError("请指定要撤销的文件路径")
                paths = [str(p) for p in raw_paths if isinstance(p, str) and p.strip()]
                cp_id = str(frame.get("checkpointId") or "")
                cp = self._checkpoints.get((provider, sid, cp_id)) if cp_id else None
                target_dir = (
                    ensure_allowed_path(cp["cwd"], self.config.allowed_roots)
                    if cp
                    else self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                )
                restored_files = await asyncio.to_thread(
                    revert_workspace_files,
                    target_dir,
                    self.config.allowed_roots,
                    paths,
                    checkpoint_tree=str(cp["beforeTree"]) if cp else None,
                )
                await send_back(
                    {
                        "type": "CheckpointReverted",
                        "provider": provider,
                        "sessionId": sid,
                        "checkpointId": cp["checkpointId"] if cp else "head",
                        "restoredFiles": restored_files,
                    }
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, target_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        "sessionId": sid,
                        "cwd": str(target_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "diff.revert_hunk":
                sid = str(frame.get("sessionId") or "")
                rel_path = str(frame.get("path") or "")
                hunk_patch = str(frame.get("patch") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                restored_files = await asyncio.to_thread(
                    revert_diff_hunk, target_dir, self.config.allowed_roots, rel_path, hunk_patch
                )
                await send_back(
                    {
                        "type": "CheckpointReverted",
                        "provider": provider,
                        "sessionId": sid,
                        "checkpointId": "hunk",
                        "restoredFiles": restored_files,
                    }
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, target_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        "sessionId": sid,
                        "cwd": str(target_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "git.commit":
                sid = str(frame.get("sessionId") or "")
                commit_msg = str(frame.get("message") or "").strip()
                raw_paths = frame.get("paths") if isinstance(frame.get("paths"), list) else None
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                commit_res = await asyncio.to_thread(
                    git_commit_changes,
                    target_dir,
                    self.config.allowed_roots,
                    commit_msg,
                    paths=[str(p) for p in raw_paths] if raw_paths else None,
                )
                await send_back(
                    {
                        "type": "GitCommitted",
                        "provider": provider,
                        "sessionId": sid,
                        **commit_res,
                    }
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, target_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        "sessionId": sid,
                        "cwd": str(target_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "terminal.preview":
                sid = str(frame.get("sessionId") or "")
                port = frame.get("port")
                result = {"type": "TerminalPreview", "provider": provider, "sessionId": sid, "port": port}
                try:
                    if not sid or type(port) is not int or not 1024 <= port <= 65535:
                        raise ValueError("请选择有效的工作区预览端口（1024–65535）")
                    if not self.config.direct.enabled:
                        raise ValueError("节点未启用局域网直连")
                    if self.terminal_manager.is_controlled(str(frame.get("terminalId") or "")):
                        raise ValueError("受控终端暂不支持从旧会话创建预览")
                    if not self.terminal_manager.is_open_for(str(frame.get("terminalId") or ""), sid):
                        raise ValueError("请先打开当前会话的节点终端")
                    self._resolve_session_dir(provider, sid)
                    urls = detect_lan_urls(1)
                    host = urlsplit(urls[0]).hostname if urls else None
                    if not host:
                        raise ValueError("节点没有可用于直连的局域网地址")
                    url = await self.port_previews.open(provider, sid, host, port, frame.get("tls") is True)
                    await send_back({**result, "previewUrl": url})
                except (ValueError, OSError, TimeoutError) as err:
                    await send_back({**result, "error": str(err) if isinstance(err, ValueError) else "节点端口不可访问"})
            elif cmd == "terminal.open":
                sid = str(frame.get("sessionId") or "")
                target_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                if (any(parent.name.casefold() == "studiolo-orch" for parent in (target_dir, *target_dir.parents))
                        or node_id and await asyncio.to_thread(self._orch_dispatcher.is_registered_session, node_id, sid)):
                    raise ValueError("已登记工作区终端需要控制租约")

                async def _term_emit(evt: dict[str, Any]) -> None:
                    await self._send_ws(ws, {"provider": provider, **evt})

                opened = await self.terminal_manager.open_terminal(
                    cwd=target_dir,
                    session_id=sid,
                    emit=_term_emit,
                    cols=int(frame.get("cols") or 100),
                    rows=int(frame.get("rows") or 28),
                )
                await send_back({"type": "TerminalOpened", "provider": provider, **opened})
            elif cmd == "terminal.input":
                tid = str(frame.get("terminalId") or "")
                if self.terminal_manager.is_controlled(tid):
                    raise ValueError("已登记工作区终端需要控制租约")
                data = str(frame.get("data") or "")
                await self.terminal_manager.send_input(tid, data)
            elif cmd == "terminal.signal":
                tid = str(frame.get("terminalId") or "")
                if self.terminal_manager.is_controlled(tid):
                    raise ValueError("已登记工作区终端需要控制租约")
                sig_name = str(frame.get("signal") or "SIGINT")
                await self.terminal_manager.send_signal(tid, sig_name)
            elif cmd == "terminal.resize":
                tid = str(frame.get("terminalId") or "")
                if self.terminal_manager.is_controlled(tid):
                    raise ValueError("已登记工作区终端需要控制租约")
                self.terminal_manager.resize_terminal(
                    tid, int(frame.get("cols") or 100), int(frame.get("rows") or 28)
                )
            elif cmd == "terminal.close":
                tid = str(frame.get("terminalId") or "")
                if self.terminal_manager.is_controlled(tid):
                    raise ValueError("已登记工作区终端需要控制租约")
                sid = str(frame.get("sessionId") or "")
                if await self.terminal_manager.close_terminal(tid):
                    await self._send_ws(
                        ws, {"type": "TerminalClosed", "provider": provider, "sessionId": sid, "terminalId": tid}
                    )
            elif cmd == "worktree.merge":
                sid = str(frame.get("sessionId") or "")
                pair = self._session_worktrees.get((provider, sid))
                if pair is None:
                    raise ValueError("当前会话未使用独立 Git Worktree 沙箱")
                base_dir, wt_dir = pair
                merge_res = await asyncio.to_thread(
                    merge_worktree_to_base, base_dir, wt_dir, self.config.allowed_roots
                )
                await send_back(
                    {
                        "type": "WorktreeMerged",
                        "provider": provider,
                        "sessionId": sid,
                        **merge_res,
                    },
                )
                diff_after = await asyncio.to_thread(get_workspace_diff, base_dir, self.config.allowed_roots)
                await self._send_ws(
                    ws,
                    {
                        "type": "DiffSnapshot",
                        "provider": provider,
                        "sessionId": sid,
                        "cwd": str(base_dir),
                        "perTurn": False,
                        **diff_after,
                    },
                )
            elif cmd == "session.rename":
                sid = str(frame.get("sessionId") or "")
                title = str(frame.get("title") or "").strip()
                if not sid or not title:
                    raise ValueError("会话 ID 与标题不能为空")
                renamed = await adapter.rename_session(session_id=sid, title=title)
                await send_back(
                    {
                        "type": "SessionRenamed",
                        "provider": provider,
                        "sessionId": sid,
                        "title": str((renamed or {}).get("title") or title),
                    }
                )
            elif cmd == "session.delete":
                sid = str(frame.get("sessionId") or "")
                if not sid:
                    raise ValueError("缺少会话 ID")
                await adapter.delete_session(session_id=sid)
                if self._core_ingest is not None:
                    await self._core_ingest.queue_deletion(sid, provider)
                for form_key in list(self._pending_form_events):
                    if form_key[:2] == (provider, sid):
                        self._pending_form_events.pop(form_key, None)
                wt_pair = self._session_worktrees.pop((provider, sid), None)
                if wt_pair is not None:
                    try:
                        await asyncio.to_thread(
                            remove_session_worktree, wt_pair[0], wt_pair[1], self.config.allowed_roots
                        )
                    except Exception:
                        pass
                self._session_cwds.pop((provider, sid), None)
                self._session_streams.pop((provider, sid), None)
                self._compaction_usage.pop((provider, sid), None)
                self._session_allowed_commands.pop((provider, sid), None)
                if provider == "hermes":
                    self._clear_external_run(sid)
                    self._last_external_run_ids.pop(sid, None)
                    self._external_run_seq.pop(sid, None)
                await self.port_previews.close((provider, sid))
                await send_back({"type": "SessionDeleted", "provider": provider, "sessionId": sid})
            elif cmd == "session.compact":
                sid = str(frame.get("sessionId") or "")
                if not sid:
                    raise ValueError("缺少会话 ID")
                key = (provider, sid)
                if self._session_busy(key):
                    raise ValueError("请等待当前会话任务结束后再压缩")
                self._compacting_sessions.add(key)
                compaction_event = self._compaction_done[key] = asyncio.Event()
                usage = self._compaction_usage.setdefault(key, CompactionUsage())
                usage.last_manual_compact_at = time.monotonic()
                # 大会话压缩要几分钟，先给前端一个「正在压缩」瞬态，否则界面像卡死
                await send_back({"type": "SessionCompacting", "provider": provider,
                                 "sessionId": sid, "active": True})
                try:
                    res = await adapter.compact_session(session_id=sid)
                finally:
                    self._compacting_sessions.discard(key)
                    self._compaction_done.pop(key, None)
                    compaction_event.set()
                    await send_back({"type": "SessionCompacting", "provider": provider,
                                     "sessionId": sid, "active": False})
                    usage.last_manual_compact_at = time.monotonic()
                await send_back(
                    {
                        "type": "SessionCompacted",
                        "provider": provider,
                        "sessionId": sid,
                        **(res or {"supported": False}),
                    }
                )
            elif cmd in ("prompt.send", "handoff.send"):
                sid = str(frame.get("sessionId") or "")
                command_id = "" if _orch_prompt else str(frame.get("commandId") or req_id or "")
                if len(command_id) > 128:
                    raise ValueError("命令 ID 过长")
                options = await self._resolve_run_permissions(provider, sid, adapter, frame.get("options") or {})
                if options.get("readOnly") and provider not in ("codex", "mock"):
                    raise ValueError("当前适配器不支持只读沙箱")
                runtime = {k: options[k] for k in ("model", "effort", "readOnly", "agent") if options.get(k)}

                if cmd == "prompt.send":
                    text = str(frame.get("text") or "")
                    raw_atts = frame.get("attachments") if isinstance(frame.get("attachments"), list) else None
                    atts = await self._materialize_attachments(provider, sid, raw_atts)
                else:
                    # 将上一节点/Agent 生成的摘要及 ArtifactRef 票据转交给当前节点执行，有密钥时同步解密落盘
                    text = str(frame.get("summary") or frame.get("text") or "")
                    raw_art = frame.get("artifact") if isinstance(frame.get("artifact"), dict) else None
                    atts = await self._materialize_attachments(provider, sid, [raw_art] if raw_art else None)
                    if raw_art and not (atts and atts[0].get("localPath")):
                        text += f"\n\n[Handoff Artifact: {raw_art.get('fileName')} id={raw_art.get('artifactId')}]"

                eff_req_id = str(req_id or uuid4().hex)
                session_dir = self._resolve_session_dir(provider, sid or None, frame.get("cwd"))
                run_key = (provider, sid)
                # 压缩期间不丢用户消息：等压缩结束（最多 10 分钟）再发。
                if not _orch_prompt and run_key in self._compacting_sessions:
                    waiter = self._compaction_done.get(run_key)
                    if waiter is not None:
                        _LOG.info("prompt.send waits for compaction: %s", run_key)
                        try:
                            await asyncio.wait_for(waiter.wait(), timeout=600)
                        except TimeoutError:
                            raise ValueError("会话上下文压缩耗时过长，请稍后重试") from None
                    if run_key in self._compacting_sessions:
                        raise ValueError("会话上下文压缩耗时过长，请稍后重试")
                busy = self._session_busy(run_key)
                steer_fn = getattr(adapter, "steer", None) if cmd == "prompt.send" and not _orch_prompt else None
                if busy and steer_fn is None:
                    raise ValueError("当前会话已有任务运行中")
                # Reserve the idle session before the SQLite claim yields to other commands.
                if not busy:
                    self._active_runs.add(run_key)
                claimed = False
                try:
                    claimed = not command_id or await asyncio.to_thread(self._claim_prompt_command, command_id)
                finally:
                    if not busy and not claimed:
                        self._active_runs.discard(run_key)
                if not claimed:
                    await send_back({"type": "DuplicateIgnored", "commandId": command_id})
                    return
                if busy:
                    try:
                        ok = await steer_fn(session_id=sid, text=text)
                    except Exception as exc:
                        await send_back({"type": "SteerRejected", "sessionId": sid,
                                         "code": "failed", "message": str(exc)[:200]})
                        return
                    await send_back({"type": "SteerAccepted" if ok else "SteerRejected",
                                     "sessionId": sid, "code": "" if ok else "not_redirected",
                                     "message": "已转为插话" if ok else "当前会话运行中，插话未被接受"})
                    return
                try:
                    try:
                        before_tree = await asyncio.to_thread(
                            create_git_checkpoint, session_dir, self.config.allowed_roots
                        )
                    except BaseException:
                        if command_id:
                            await asyncio.to_thread(self._release_prompt_command, command_id)
                        raise
                    head = await self._session_stream_head(sid)
                except BaseException:
                    self._active_runs.discard(run_key)
                    raise
                prompt = PromptEvents(eff_req_id, text, atts) if self._session_event_log is not None else None
                base_emit, on_approval = self._build_run_callbacks(ws, provider=provider, options=options)
                turn_state: dict[str, Any] = {"runId": None, "checkpointed": False}
                codex_settled = False
                if provider == "hermes":
                    self._clear_external_run(sid)
                stream = self._session_streams.get(run_key)
                if head is not None and (stream is None or stream.epoch != head[0]):
                    epoch, sequence = head
                    stream = SessionStream(epoch=epoch, sequence=sequence)
                elif stream is None:
                    _LOG.info("Session event store disabled, using an in-memory stream (session=%s)", sid)
                    stream = SessionStream()
                self._session_streams[run_key] = stream
                stream.turn_start = stream.sequence
                stream.run_id = eff_req_id
                self._session_streams.move_to_end(run_key)
                while len(self._session_streams) > 16:
                    # 仅保护本地运行中的 stream 不被淘汰，与压缩/外部运行态无关。
                    oldest = next((key for key in self._session_streams if key not in self._active_runs), None)
                    if oldest is None:
                        break
                    del self._session_streams[oldest]

                async def wrapped_emit(evt: dict[str, Any]) -> None:
                    nonlocal codex_settled
                    if codex_settled:
                        # Codex can reuse this emitter after the next run owns the session stream.
                        current_ws = self._ws
                        try:
                            await self._send_ws(
                                current_ws, evt, provider=provider, stream=self._session_streams.get(run_key),
                                forward=current_ws is not None,
                            )
                        except (OSError, websockets.ConnectionClosed):
                            _LOG.debug("Late Codex frame could not reach Core", exc_info=True)
                        return
                    if cmd == "handoff.send" and evt.get("type") == "Accepted":
                        evt = {**evt, "handoffSummary": str(frame.get("summary") or frame.get("text") or ""),
                               "handoffSource": str(frame.get("sourceSessionKey") or "")[:512]}
                    if _orch_prompt:
                        evt = {**evt, "requestId": eff_req_id}
                    if evt.get("runId"):
                        turn_state["runId"] = str(evt["runId"])
                        stream.run_id = turn_state["runId"]
                        if prompt is not None:
                            prompt.turn_id = stream.run_id
                    if evt.get("type") == "Completed" and not turn_state["checkpointed"]:
                        turn_state["checkpointed"] = True
                        if before_tree and not options.get("readOnly"):
                            after_tree = await asyncio.to_thread(
                                create_git_checkpoint, session_dir, self.config.allowed_roots
                            )
                            if after_tree and after_tree != before_tree:
                                cp_id = f"cp-{uuid4().hex[:8]}"
                                diff_data = await asyncio.to_thread(
                                    get_workspace_diff,
                                    session_dir,
                                    self.config.allowed_roots,
                                    base_tree=before_tree,
                                    target_tree=after_tree,
                                )
                                run_id_eff = turn_state["runId"] or str(evt.get("runId") or "")
                                self._checkpoints[(provider, sid, cp_id)] = {
                                    "checkpointId": cp_id,
                                    "provider": provider,
                                    "sessionId": sid,
                                    "cwd": str(session_dir),
                                    "beforeTree": before_tree,
                                    "afterTree": after_tree,
                                    "runId": run_id_eff,
                                    "requestId": eff_req_id,
                                    "summary": diff_data.get("summary") or {},
                                }
                                self._checkpoint_order.setdefault((provider, sid), []).append(cp_id)
                                await base_emit(
                                    {
                                        "type": "CheckpointCreated",
                                        "sessionId": sid,
                                        "checkpointId": cp_id,
                                        **({"runId": run_id_eff} if run_id_eff else {}),
                                        "requestId": eff_req_id,
                                        "summary": diff_data.get("summary") or {},
                                    }
                                )
                                await base_emit(
                                    {
                                        "type": "DiffSnapshot",
                                        "sessionId": sid,
                                        **({"runId": run_id_eff} if run_id_eff else {}),
                                        "cwd": str(session_dir),
                                        "perTurn": True,
                                        **diff_data,
                                    }
                                )
                    self._track_pending_form({"provider": provider, **evt})
                    await self._send_ws(ws, evt, provider=provider, stream=stream, prompt=prompt)
                    if provider == "codex" and evt.get("type") in ("Completed", "Failed"):
                        codex_settled = True

                if _orch_prompt and frame.get("_orchWorktreeCwd") is not None:
                    runtime["_orchWorktreeCwd"] = frame["_orchWorktreeCwd"]
                extra_kwargs = {"options": runtime} if runtime else {}
                try:
                    await adapter.send_prompt(
                        session_id=sid,
                        text=text,
                        request_id=eff_req_id,
                        emit=wrapped_emit,
                        request_approval=on_approval,
                        attachments=atts,
                        **extra_kwargs,
                    )
                except Exception as err:
                    # 运行中收到“新提示”：上游会以「当前会话已有任务运行中」拒绝。
                    # 这里降级为插话，保证用户点发送的每一条消息都能送达（老客户端也能用）。
                    if cmd == "prompt.send" and not _orch_prompt and "当前会话已有任务运行中" in str(err):
                        steered = False
                        steer_text = merge_prompt_with_attachments(text, atts)
                        for name in ("steer", "steer_external"):
                            steer_fn = getattr(adapter, name, None)
                            if steer_fn is None:
                                continue
                            try:
                                steered = bool(await steer_fn(session_id=sid, text=steer_text))
                            except Exception:  # noqa: BLE001
                                steered = False
                            if steered:
                                break
                        if steered:
                            _LOG.info("prompt.send during active run -> steered (session=%s)", sid)
                            await wrapped_emit({
                                "type": "Accepted", "sessionId": sid, "requestId": eff_req_id,
                                "runId": turn_state["runId"] or eff_req_id, "steered": True,
                            })
                            return
                    if command_id and not turn_state["runId"]:
                        await asyncio.to_thread(self._release_prompt_command, command_id)
                    if not _orch_prompt:
                        _LOG.exception("prompt failed (provider=%s)", provider)
                    await wrapped_emit({
                        "type": "Failed", "sessionId": sid, "requestId": eff_req_id,
                        "runId": turn_state["runId"] or eff_req_id,
                        "code": (
                            err.code if isinstance(err, (ResumeTimeoutError, OpenCodeOrchModelUnavailable))
                            else "path_forbidden" if isinstance(err, PathOutsideAllowedRootsError)
                            else "node_execution_error"
                        ),
                        "message": "Could not run orchestration prompt" if _orch_prompt else str(err) or type(err).__name__,
                    })
                finally:
                    # 释放本次本地回合的并发守卫（非运行态查询）。
                    self._active_runs.discard(run_key)
            elif cmd == "prompt.steer":
                sid = str(frame.get("sessionId") or "")
                text = str(frame.get("text") or "").strip()
                steer_fn = getattr(adapter, "steer", None)
                if not text or steer_fn is None:
                    await send_back({"type": "SteerRejected", "sessionId": sid,
                                     "code": "unsupported", "message": "当前 Agent 不支持插话"})
                    return
                key = (provider, sid)
                is_running, _ = await self._session_running(adapter, key)
                # A local run can start while the probe is in flight.
                local_active = key in self._active_runs
                probed_running = is_running and not local_active
                if not local_active:
                    if not (probed_running and isinstance(adapter, HermesWsAdapter)):
                        await send_back({"type": "SteerRejected", "sessionId": sid,
                                         "code": "idle", "message": "当前没有运行中的回合"})
                        return
                    steer_fn = adapter.steer_external
                try:
                    ok = await steer_fn(session_id=sid, text=text)
                except Exception as exc:  # noqa: BLE001
                    if local_active:
                        await send_back({"type": "SteerRejected", "sessionId": sid,
                                         "code": "failed", "message": str(exc)[:200]})
                        return
                    _LOG.debug("Hermes external steer failed: %s", type(exc).__name__)
                    ok = False
                await send_back({"type": "SteerAccepted" if ok else "SteerRejected",
                                 "sessionId": sid, "code": "" if ok else "not_redirected",
                                 "message": "" if ok else "上游未接受插话（可能已排队）"})
                return
            elif cmd == "prompt.cancel":
                sid = str(frame.get("sessionId") or "")
                key = (provider, sid)
                reply = {"type": "RunStopStatus", "provider": provider, "sessionId": sid, "runId": frame.get("runId")}
                # 仅支持取消本节点持有的本地运行回合（不含压缩或外部回合）。
                if key not in self._active_runs:
                    await send_back({**reply, "status": "error", "message": "当前会话已无运行中的任务"})
                    return
                try:
                    await adapter.cancel(session_id=sid, run_id=frame.get("runId"))
                except Exception:
                    _LOG.exception("cancel failed (provider=%s)", provider)
                    await send_back({**reply, "status": "error", "message": "代理未接受停止请求"})
                    return
                for call_id, event in list(self._pending_approval_events.items()):
                    if (event["provider"], event["sessionId"]) == key:
                        pending = self._pending_approvals.get(call_id)
                        if pending and not pending.done():
                            pending.set_result("deny")
                await send_back({**reply, "status": "accepted"})
        except ResumeTimeoutError as err:
            if _orch_prompt:
                raise
            await send_back(
                {
                    "type": "Failed",
                    "code": err.code,
                    "provider": provider,
                    **({"sessionId": frame.get("sessionId")} if frame.get("sessionId") else {}),
                    **({"requestId": frame.get("requestId")} if frame.get("requestId") else {}),
                    "message": str(err),
                }
            )
        except PathOutsideAllowedRootsError as err:
            if _orch_prompt:
                raise
            await send_back(
                {
                    "type": "Failed",
                    "code": "path_forbidden",
                    "provider": provider,
                    **({"sessionId": frame.get("sessionId")} if frame.get("sessionId") else {}),
                    **({"requestId": frame.get("requestId")} if frame.get("requestId") else {}),
                    "message": str(err),
                }
            )
        except Exception as err:
            if _orch_prompt:
                raise
            # 空的 str(err) 会让 app 只显示一个没有原因的 node_execution_error，
            # 所以把完整堆栈写进节点日志，排查时不用再猜。
            # 「会话正被别处运行」是可预期状态，不该刷堆栈。
            if getattr(err, "code", None) == "session_busy_elsewhere":
                _LOG.info("command %s deferred: %s", frame.get("type"), err)
            else:
                _LOG.exception("command %s failed (provider=%s)", frame.get("type"), provider)
            detail = str(err) or type(err).__name__
            await send_back(
                {
                    "type": "Failed",
                    "code": "node_execution_error",
                    "provider": provider,
                    "sessionId": None if cmd == "provider.metrics.snapshot" else frame.get("sessionId"),
                    **({"requestId": frame.get("requestId")} if frame.get("requestId") else {}),
                    "message": detail,
                }
            )

    async def run_once(self) -> None:
        hello = await self.build_hello()
        async with websockets.connect(self.config.ws_url, open_timeout=10.0) as ws:
            self._ws = ws
            self._register_external_event_handlers()
            await self._send_ws(ws, {"type": "auth", "token": self.config.node_token, "hello": hello})
            ready = json.loads(await ws.recv())
            if ready.get("type") != "NodeReady":
                raise RuntimeError(f"Unexpected handshake frame: {ready}")
            if self._maintenance:
                self._maintenance_node_id = ready.get('nodeId') if planner_uuid(ready.get('nodeId')) else None
                self._maintenance_heartbeat = None
            self.workspace_terminal_control.connect(
                ws, ready.get("nodeId"), ready.get("controlConnectionId"), ready.get("serverCapabilities"),
            )
            if planner_uuid(ready.get("nodeId")):
                self._planner_connection = (ws, ready["nodeId"])
            if ready.get("nodeId"):
                self._command_scope = sha256(f"{self.config.core_url}\n{ready['nodeId']}".encode()).hexdigest()

            async def send_effort_update(event: dict[str, Any]) -> None:
                try:
                    await self._send_ws(ws, event)
                except websockets.ConnectionClosed:
                    pass

            hermes = self.adapters.get("hermes")
            if isinstance(hermes, HermesAdapter):
                hermes.on_effort_update = send_effort_update

            async def heartbeat_loop() -> None:
                if self._maintenance is None:
                    while True:
                        await asyncio.sleep(30.0)
                        await self._send_ws(ws, {"type": "NodeHeartbeat", "adapters": await self.probe_adapters()})
                # The same authenticated socket remains alive while fenced.
                # No optimistic acknowledgment from the hello/NodeReady alone.
                last_sent, prior_hold = time.monotonic(), False
                while True:
                    held = self._maintenance.held()
                    if held != prior_hold or time.monotonic() - last_sent >= (5 if held else 30):
                        await self._send_ws(ws, {'type': 'NodeHeartbeat', 'adapters': await self.probe_adapters(),
                                                 'transferEndpoints': self.build_transfer_endpoints()})
                        self._maintenance_heartbeat = time.time()
                        last_sent, prior_hold = time.monotonic(), held
                    await asyncio.sleep(1)

            hb_task = asyncio.create_task(heartbeat_loop())
            bg_tasks: set[asyncio.Task[None]] = set()
            if self.config.orch_dispatch_enabled:
                async def reconcile_loop() -> None:
                    while True:
                        if self._maintenance is None:
                            await self._orch_dispatcher.reconcile_reports(ready.get("nodeId"))
                        elif not self._maintenance.held() or self._orch_dispatcher._dispatches:
                            # A previously admitted dispatch can still deliver its receipt.
                            with self._maintenance.work():
                                await self._orch_dispatcher.reconcile_reports(ready.get("nodeId"))
                        await asyncio.sleep(15.0)
                reconcile = asyncio.create_task(reconcile_loop())
                bg_tasks.add(reconcile)
                reconcile.add_done_callback(bg_tasks.discard)
            try:
                async for raw in ws:
                    frame = json.loads(raw)
                    if not isinstance(frame, dict):
                        continue
                    task = asyncio.create_task(self.handle_command(ws, frame, node_id=ready.get("nodeId")))
                    bg_tasks.add(task)
                    task.add_done_callback(bg_tasks.discard)
            finally:
                self._maintenance_heartbeat = None  # prior connection's sends cannot verify a reconnect
                if self._maintenance:
                    self._refresh_maintenance(None)
                self._planner_connection = None
                self.workspace_terminal_control.disconnect(ws)
                if self._ws is ws:
                    self._ws = None
                if isinstance(hermes, HermesAdapter):
                    hermes.on_effort_update = None
                hb_task.cancel()
                # External tasks survive disconnect so queued frames can still be recorded.
                for t in bg_tasks:
                    t.cancel()
                await asyncio.gather(hb_task, *bg_tasks, return_exceptions=True)
                await self.port_previews.close()

    async def run_forever(self) -> None:
        direct_server: uvicorn.Server | None = None
        direct_task: asyncio.Task[None] | None = None
        if self.direct_store is not None:
            app = create_direct_transfer_app(self.direct_store)
            if self._maintenance:
                app = self._maintenance.guard_app(app)
            uv_cfg = uvicorn.Config(
                app,
                host=self.config.direct.bind_host,
                port=self.config.direct.port,
                log_level="warning",
            )
            direct_server = uvicorn.Server(uv_cfg)
            direct_task = asyncio.create_task(direct_server.serve())

        maintenance_task = asyncio.create_task(self._maintenance_monitor()) if self._maintenance else None
        backoff = 1.0
        try:
            if self._core_ingest is not None:
                await self._core_ingest.start()
            while True:
                try:
                    await self.run_once()
                    backoff = 1.0
                except Exception:
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 2.0)
        finally:
            if maintenance_task is not None:
                maintenance_task.cancel()
                await asyncio.gather(maintenance_task, return_exceptions=True)
            if self._core_ingest is not None:
                await self._core_ingest.stop()
            if self._core_ingest_store is not None:
                await asyncio.to_thread(self._core_ingest_store.close)
            await self.terminal_manager.close_all()
            await asyncio.gather(*(a.close() for a in self.adapters.values()), return_exceptions=True)
            await asyncio.gather(*self._external_event_tasks, return_exceptions=True)
            await self._orch_dispatcher.finish_reports()
            if self._session_event_log is not None:
                await asyncio.to_thread(self._session_event_log.store.close)
            if direct_server is not None:
                direct_server.should_exit = True
            if direct_task is not None:
                await direct_task
