"""Drive the local Antigravity CLI over ACP."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any
from uuid import uuid4

from ..config import PathOutsideAllowedRootsError, ensure_allowed_path
from .acp_support import extract_diff_content, normalize_tool_call, normalize_tool_update, normalize_usage, version_at_least
from .base import (
    AdapterProbe,
    AgentAdapter,
    ApprovalCallback,
    EventEmitter,
    build_token_usage_event,
    build_tool_call_update,
    merge_prompt_with_attachments,
    prepare_session_dir,
    safe_token_int,
)
from .jsonrpc import JsonRpcError, JsonRpcServerError, StdioJsonRpcProcess, server_request_id


_CAPABILITIES = ("chat", "history", "approval", "worktree", "models", "session-model", "session-effort", "context-usage")
_CANCELLED = {"outcome": {"outcome": "cancelled"}}


class _AgyError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _prompt_error(err: Exception) -> tuple[str, str]:
    message = str(err) or type(err).__name__
    lowered = message.lower()
    if isinstance(err, _AgyError):
        return err.code, message
    if "resource_exhausted" in lowered or "quota" in lowered:
        return "agy_quota_exhausted", message
    if (isinstance(err, JsonRpcError) and err.code == -32000
            or any(hint in lowered for hint in ("auth required", "authentication required", "not logged in", "unauthenticated"))):
        return "agy_auth_required", "请先在终端运行 agy acp --login"
    if isinstance(err, (BrokenPipeError, ConnectionResetError)) or message == "JSON-RPC process closed":
        return "agy_process_closed", message
    if isinstance(err, FileNotFoundError):
        return "agy_missing", message
    return "agy_error", message


@dataclass
class _Session:
    cwd: Path
    worktree_path: str | None = None
    title: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    has_history: bool = False
    model: str | None = None
    effort: str | None = None
    context: dict[str, Any] | None = None

    def runtime_fields(self) -> dict[str, str | None]:
        return {"currentModel": self.model, "currentEffort": self.effort}

    def remember_runtime(self, result: dict[str, Any]) -> None:
        options = {
            option.get("id"): option.get("currentValue")
            for option in result.get("configOptions") or []
            if isinstance(option, dict)
        }
        models = result.get("models") or {}
        self.model = options.get("model") or models.get("currentModelId") or self.model
        self.effort = options.get("thought_level") or self.effort


@dataclass
class _Turn:
    request_id: str
    emit: EventEmitter
    approve: ApprovalCallback
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    approval_requests: set[int | str] = field(default_factory=set)
    proc: StdioJsonRpcProcess | None = None
    cancel_requested: bool = False


def _append_chunk(history: list[dict[str, Any]], role: str, text: str) -> None:
    if history and history[-1]["role"] == role:
        history[-1]["text"] += text
    else:
        history.append({"role": role, "text": text})


class AntigravityAdapter(AgentAdapter):
    provider = "antigravity"

    def __init__(
        self,
        allowed_roots: tuple[Path, ...],
        *,
        command: str = "agy",
        args: tuple[str, ...] | list[str] = (),
        geminiDir: str = "",
        appDataDir: str = "",
        clientInfo: dict[str, Any] | None = None,
        dangerouslySkipPermissions: bool = False,
        minVersion: str = "1.5.1",
        env: dict[str, str] | None = None,
    ) -> None:
        self.allowed_roots = allowed_roots
        self.command = command or "agy"
        self._acp_args = ["acp", *args]
        if geminiDir:
            self._acp_args.extend(("--gemini-dir", geminiDir))
        if appDataDir:
            self._acp_args.extend(("--app-data-dir", appDataDir))
        if dangerouslySkipPermissions is True:
            self._acp_args.append("--dangerously-skip-permissions")
        self._client_info = dict(clientInfo) if clientInfo is not None else {"name": "studiolo", "version": "0.9.14"}
        self._min_version = minVersion
        self._env = dict(env or {})
        self._proc: StdioJsonRpcProcess | None = None
        self._process_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._session_capabilities: set[str] = set()
        self._sessions: dict[str, _Session] = {}
        self._loaded_sessions: set[str] = set()
        self._replays: dict[str, list[dict[str, Any]]] = {}
        self._turns: dict[str, _Turn] = {}

    def _child_env(self) -> dict[str, str]:
        return {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "1", **self._env}

    def _resolve_command(self, env: dict[str, str]) -> str | None:
        resolved = shutil.which(self.command, path=env.get("PATH"))
        if resolved:
            return str(Path(resolved).absolute())
        path = Path(self.command)
        return self.command if path.is_absolute() and path.is_file() else None

    async def probe(self) -> AdapterProbe:
        env = self._child_env()
        command = self._resolve_command(env)
        version = ""
        status = "unavailable"
        if command:
            try:
                version_result = await asyncio.to_thread(
                    subprocess.run, [command, "--version"], env=env, capture_output=True,
                    text=True, errors="replace", timeout=4,
                )
                lines = (version_result.stdout or version_result.stderr).strip().splitlines()
                version = lines[0] if lines else ""
                help_result = await asyncio.to_thread(
                    subprocess.run, [command, "acp", "--help"], env=env, capture_output=True,
                    text=True, errors="replace", timeout=4,
                )
                if version_result.returncode == help_result.returncode == 0 and "acp" in (
                    help_result.stdout + help_result.stderr
                ).lower():
                    status = "ready" if version_at_least(version, self._min_version) else "error"
            except (OSError, subprocess.TimeoutExpired):
                pass
        return AdapterProbe(self.provider, version, status, _CAPABILITIES)

    async def _stop_acp(self) -> None:
        proc, self._proc = self._proc, None
        self._session_capabilities.clear()
        self._loaded_sessions.clear()
        for session in self._sessions.values():
            session.has_history = False
            session.context = None
        if proc is not None:
            await proc.stop()

    async def _ensure_acp(self) -> StdioJsonRpcProcess:
        async with self._process_lock:
            if self._proc is not None and self._proc.is_alive():
                return self._proc
            await self._stop_acp()
            env = self._child_env()
            command = self._resolve_command(env)
            if command is None:
                raise _AgyError("agy_missing", f"未找到 Antigravity CLI：{self.command}")
            proc = StdioJsonRpcProcess(
                [command, *self._acp_args], cwd=self.allowed_roots[0], env=env, auto_start=False,
                on_notification=self._on_acp_update, on_request=self._on_acp_request,
            )
            try:
                await proc.start()
                result = await proc.call("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": False}, "terminal": False},
                    "clientInfo": self._client_info,
                })
                info = (result or {}).get("agentInfo") or {}
                if "Antigravity" not in str(info.get("name") or ""):
                    raise _AgyError("agy_error", "ACP 握手未返回 Antigravity agentInfo")
                version = str(info.get("version") or "")
                if not version_at_least(version, self._min_version):
                    raise _AgyError("agy_version_unsupported", f"Antigravity {version} 需要升级至 {self._min_version} 或以上")
                agent_caps = result.get("agentCapabilities") or {}
                session_caps = agent_caps.get("sessionCapabilities", result.get("sessionCapabilities")) or {}
                self._session_capabilities = {
                    name for name in ("resume", "list", "load")
                    if name in session_caps and session_caps[name] is not False and session_caps[name] is not None
                }
            except BaseException:
                await proc.stop()
                raise
            self._proc = proc
            return proc

    async def close(self) -> None:
        async with self._process_lock:
            await self._stop_acp()

    async def _session_rows(self, proc: StdioJsonRpcProcess) -> AsyncIterator[dict[str, Any]]:
        if "list" not in self._session_capabilities:
            return
        params: dict[str, Any] = {}
        seen = set()
        while True:
            result = await proc.call("session/list", params)
            for row in result.get("sessions") or []:
                sid, cwd = row.get("sessionId"), row.get("cwd")
                if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not Path(cwd).is_absolute():
                    continue
                try:
                    safe_cwd = ensure_allowed_path(cwd, self.allowed_roots)
                except PathOutsideAllowedRootsError:
                    continue
                self._sessions.setdefault(sid, _Session(safe_cwd, title=row.get("title")))
                yield {"sessionId": sid, "provider": self.provider, "cwd": str(safe_cwd),
                       "title": row.get("title") or sid, "updatedAt": row.get("updatedAt")}
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen:
                return
            seen.add(cursor)
            params = {"cursor": cursor}

    async def list_sessions(self, *, page: int = 1, limit: int = 30) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        offset = (max(1, page) - 1) * limit
        rows = []
        proc = await self._ensure_acp()
        async for row in self._session_rows(proc):
            rows.append(row)
            if len(rows) == offset + limit:
                break
        return rows[offset:]

    async def _load_session(self, proc: StdioJsonRpcProcess, sid: str, session: _Session) -> None:
        replay: list[dict[str, Any]] = []
        self._replays[sid] = replay
        try:
            result = await proc.call("session/load", {"sessionId": sid, "cwd": str(session.cwd), "mcpServers": []})
        finally:
            self._replays.pop(sid, None)
        session.remember_runtime(result or {})
        session.history = replay
        session.has_history = True
        self._loaded_sessions.add(sid)

    async def _resume_session(self, proc: StdioJsonRpcProcess, sid: str, session: _Session) -> None:
        if "resume" in self._session_capabilities:
            result = await proc.call("session/resume", {"sessionId": sid, "cwd": str(session.cwd)})
            session.remember_runtime(result or {})
            self._loaded_sessions.add(sid)
        elif "load" in self._session_capabilities:
            await self._load_session(proc, sid, session)
        else:
            raise _AgyError("agy_error", "当前 Antigravity ACP 不支持恢复会话")

    async def open_session(
        self, *, cwd: str, session_id: str | None = None, use_worktree: bool = False,
    ) -> dict[str, Any]:
        async with self._session_lock:
            proc = await self._ensure_acp()
            path, worktree = await asyncio.to_thread(
                prepare_session_dir, cwd, self.allowed_roots,
                session_id=session_id or uuid4().hex, use_worktree=use_worktree,
            )
            existing = self._sessions.get(session_id) if session_id else None
            if session_id in self._turns:
                if existing is None or path != existing.cwd:
                    raise ValueError("当前会话已有任务运行中")
                session = existing
                sid = session_id
            else:
                session = _Session(path, worktree, title=existing.title if existing else None)
                if session_id:
                    sid = session_id
                    if "load" in self._session_capabilities:
                        await self._load_session(proc, sid, session)
                    else:
                        await self._resume_session(proc, sid, session)
                else:
                    result = await proc.call("session/new", {"cwd": str(path), "mcpServers": []})
                    sid = (result or {}).get("sessionId")
                    if not isinstance(sid, str) or not sid:
                        raise _AgyError("agy_error", "Antigravity 未返回会话 ID")
                    session.remember_runtime(result)
                    session.has_history = True
                    self._loaded_sessions.add(sid)
                self._sessions[sid] = session
        return {"sessionId": sid, "provider": self.provider, "cwd": str(session.cwd),
                "worktreePath": session.worktree_path, "title": session.title or f"Antigravity ({session.cwd.name})",
                **session.runtime_fields()}

    async def get_history(self, *, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        async with self._session_lock:
            session = self._sessions.get(session_id)
            if session_id not in self._turns:
                proc = await self._ensure_acp()
                if session is None:
                    async for row in self._session_rows(proc):
                        if row["sessionId"] == session_id:
                            session = self._sessions[session_id]
                            break
                if session is not None and not session.has_history and "load" in self._session_capabilities:
                    await self._load_session(proc, session_id, session)
            return [row.copy() for row in session.history[-limit:]] if session else []

    async def get_context_usage(self, *, session_id: str) -> dict[str, Any] | None:
        session = self._sessions.get(session_id)
        return session.context.copy() if session and session.context is not None else None

    async def set_session_model(self, *, session_id: str, model_id: str) -> dict[str, Any]:
        return await self._set_runtime(session_id, "session/set_model", {"modelId": model_id}, "currentModel")

    async def set_session_effort(self, *, session_id: str, effort: str) -> dict[str, Any]:
        return await self._set_runtime(
            session_id, "session/set_config_option", {"configId": "thought_level", "value": effort}, "currentEffort",
        )

    async def _set_runtime(self, sid: str, method: str, params: dict[str, str], field: str) -> dict[str, Any]:
        async with self._session_lock:
            if sid in self._turns:
                raise ValueError("当前会话已有任务运行中")
            session = self._sessions[sid]
            proc = await self._ensure_acp()
            await self._apply_runtime(proc, session, sid, method, params)
            return {field: session.runtime_fields()[field]}

    async def _apply_runtime(
        self, proc: StdioJsonRpcProcess, session: _Session, sid: str, method: str, params: dict[str, str],
    ) -> None:
        if sid not in self._loaded_sessions:
            await self._resume_session(proc, sid, session)
        result = await proc.call(method, {"sessionId": sid, **params})
        if result and result.get("configOptions"):
            session.remember_runtime(result)
        elif "resume" in self._session_capabilities:
            await self._resume_session(proc, sid, session)

    async def send_prompt(
        self, *, session_id: str, text: str, request_id: str, emit: EventEmitter,
        request_approval: ApprovalCallback, attachments: list[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        sid = session_id
        if sid in self._turns:
            raise ValueError("当前会话已有任务运行中")
        prompt = merge_prompt_with_attachments(text, attachments)
        if len(prompt.encode("utf-8")) > 128 * 1024:
            raise ValueError("agy_prompt_too_large")
        turn = self._turns[sid] = _Turn(request_id, emit, request_approval)
        proc = None
        frame = {"sessionId": sid, "runId": request_id, "requestId": request_id, "provider": self.provider}
        try:
            async with self._session_lock:
                proc = await self._ensure_acp()
                session = self._sessions.get(sid)
                if session is None:
                    raise _AgyError("agy_error", f"未知 Antigravity 会话：{sid}")
                if sid not in self._loaded_sessions:
                    await self._resume_session(proc, sid, session)
                if model := (options or {}).get("model"):
                    await self._apply_runtime(proc, session, sid, "session/set_model", {"modelId": model})
                if effort := (options or {}).get("effort"):
                    await self._apply_runtime(proc, session, sid, "session/set_config_option",
                                              {"configId": "thought_level", "value": effort})
            await emit({"type": "Accepted", **frame, **session.runtime_fields()})
            if turn.cancel_requested:
                result = {"stopReason": "cancelled"}
            else:
                session.history.append({"role": "user", "text": text})
                turn.proc = proc
                result = await proc.call("session/prompt", {
                    "sessionId": sid, "prompt": [{"type": "text", "text": prompt}],
                }, timeout=None)
            if isinstance(usage := result.get("usage"), dict):
                counts = normalize_usage(usage)
                await emit(build_token_usage_event(
                    session_id=sid, run_id=request_id, request_id=request_id, model=session.model,
                    input_tokens=counts["inputTokens"], cached_input_tokens=counts["cachedInputTokens"],
                    output_tokens=counts["outputTokens"], reasoning_tokens=counts["reasoningTokens"],
                    total_tokens=counts["totalTokens"],
                ))
            if result.get("stopReason") in ("cancelled", "canceled"):
                terminal = {"type": "Failed", "code": "cancelled", "message": "已中断当前 Antigravity 任务"}
            else:
                terminal = {"type": "Completed"}
        except Exception as err:
            code, message = _prompt_error(err)
            terminal = {"type": "Failed", "code": code, "message": message}
        finally:
            self._turns.pop(sid, None)
            if proc is not None:
                for request in turn.approval_requests:
                    proc.cancel_server_request(request)
        await emit({**terminal, **frame})

    async def cancel(self, *, session_id: str, run_id: str | None = None) -> None:
        turn = self._turns.get(session_id)
        if turn is None or (run_id and turn.request_id != run_id):
            return
        turn.cancel_requested = True
        if turn.proc is not None:
            await turn.proc.notify("session/cancel", {"sessionId": session_id})

    async def _on_acp_update(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        sid = params.get("sessionId")
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else None
        if (replay := self._replays.get(sid)) is not None:
            roles = {"user_message_chunk": "user", "agent_message_chunk": "assistant"}
            if kind in roles and isinstance(text, str) and text:
                _append_chunk(replay, roles[kind], text)
            return

        turn = self._turns.get(sid)
        if turn is None or turn.proc is None:
            return
        session = self._sessions[sid]
        frame = {"sessionId": sid, "runId": turn.request_id, "requestId": turn.request_id, "provider": self.provider}
        if kind in ("agent_message_chunk", "agent_thought_chunk") and isinstance(text, str) and text:
            event_type = "TextDelta" if kind == "agent_message_chunk" else "ThoughtDelta"
            if event_type == "TextDelta":
                _append_chunk(session.history, "assistant", text)
            await turn.emit({"type": event_type, "text": text, **frame})
        elif kind in ("tool_call", "tool_call_update"):
            await self._emit_tool(turn, frame, update)
        elif kind == "usage_update" and "used" in update:
            session.context = {"usedTokens": safe_token_int(update["used"]),
                               "capacityTokens": safe_token_int(update.get("size")), "source": "reported"}
            await turn.emit({"type": "ContextUsage", "contextUsage": session.context.copy(),
                             **session.runtime_fields(), **frame})

    async def _emit_tool(self, turn: _Turn, frame: dict[str, Any], update: dict[str, Any]) -> None:
        is_start = update["sessionUpdate"] == "tool_call"
        tool = normalize_tool_call(update) if is_start else normalize_tool_update(update)
        call_id = tool["callId"]
        if not isinstance(call_id, str) or not call_id:
            return
        previous = turn.tools.get(call_id, {})
        if is_start:
            tool["status"] = "running"
        elif update.get("status") is None:
            tool["status"] = previous.get("status", "running")
        tool = {**previous, **{key: value for key, value in tool.items() if value is not None}}
        if "locations" in update:
            tool["locations"] = update["locations"]
        turn.tools[call_id] = tool

        event = build_tool_call_update(
            session_id=frame["sessionId"], call_id=call_id, name=tool.get("name"), title=tool.get("title"),
            status=tool["status"], tool_kind=tool.get("kind"), tool_input=tool.get("input"),
            output=tool.get("output"),
        )
        if "locations" in tool:
            event["locations"] = tool["locations"]
        if (diff := extract_diff_content(update.get("content"))) is not None:
            event["detail"] = diff
        if is_start:
            await turn.emit({**event, **frame, "type": "ToolCall"})
        await turn.emit({**event, **frame})

    async def _on_acp_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId")
        if method == "session/request_permission":
            return await self._request_permission(sid, params)
        if method == "elicitation/create":
            return {"action": "decline"}
        if method == "fs/read_text_file":
            session = self._sessions.get(sid)
            path = params.get("path")
            if session is None or not isinstance(path, str) or not path:
                raise JsonRpcServerError(-32602, "Invalid file read request")
            try:
                safe_path = ensure_allowed_path(session.cwd / path, self.allowed_roots)
                content = await asyncio.to_thread(safe_path.read_text, encoding="utf-8")
            except (OSError, UnicodeError) as err:
                raise JsonRpcServerError(-32000, str(err)) from err
            line, limit = params.get("line"), params.get("limit")
            if line is not None or limit is not None:
                start = max(0, safe_token_int(line) - 1)
                end = start + safe_token_int(limit) if limit is not None else None
                content = "".join(content.splitlines(keepends=True)[start:end])
            return {"content": content}
        raise JsonRpcServerError(-32601, f"Unsupported ACP method: {method}")

    async def _request_permission(self, sid: str, params: dict[str, Any]) -> dict[str, Any]:
        turn = self._turns.get(sid)
        tool = params.get("toolCall") or {}
        call_id = tool.get("toolCallId")
        if turn is None or not isinstance(call_id, str) or not call_id or call_id.startswith("interaction_"):
            return _CANCELLED
        execute = tool.get("kind") == "execute"
        raw_input = tool.get("rawInput") or {}
        command = raw_input.get("CommandLine") if execute and isinstance(raw_input, dict) else None
        command = str(command or tool.get("title") or "Antigravity tool action")
        request = server_request_id.get()
        if request is not None:
            turn.approval_requests.add(request)
        try:
            async with asyncio.timeout(300):
                decision = await turn.approve(sid, call_id, command, "high" if execute else "medium")
        except TimeoutError:
            decision = "deny"
        finally:
            turn.approval_requests.discard(request)
        wanted = "allow_once" if decision in ("allow_once", "allow_session") else "reject_once"
        chosen = next((option.get("optionId") for option in params.get("options") or []
                       if option.get("kind") == wanted), None)
        if chosen:
            return {"outcome": {"outcome": "selected", "optionId": chosen}}
        return _CANCELLED
