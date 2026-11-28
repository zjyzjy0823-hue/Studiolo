"""Drive the local Antigravity CLI over ACP."""

import asyncio
from collections.abc import AsyncIterator
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any
from uuid import uuid4

from ..config import PathOutsideAllowedRootsError, ensure_allowed_path
from .acp_support import (
    extract_diff_content,
    model_config_options,
    normalize_tool_call,
    normalize_tool_update,
    normalize_usage,
    parse_model_state,
    parse_quota_payload,
    permission_option_id,
    split_tier,
    update_steps_items,
    version_at_least,
)
from .base import (
    AdapterProbe,
    AgentAdapter,
    ApprovalCallback,
    EventEmitter,
    build_token_usage_event,
    build_todo_updated_event,
    build_tool_call_update,
    merge_prompt_with_attachments,
    prepare_session_dir,
    safe_token_int,
)
from .jsonrpc import JsonRpcError, JsonRpcServerError, StdioJsonRpcProcess, server_request_id


_CAPABILITIES = (
    "chat", "history", "approval", "worktree", "models", "session-model", "session-effort",
    "context-usage", "subscription-quota",
)
_CANCELLED = {"outcome": {"outcome": "cancelled"}}


class _AgyError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        # Non-prompt commands surface the exception text through the daemon.
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


def _classify_error(err: Exception) -> _AgyError:
    message = str(err) or type(err).__name__
    if isinstance(err, (BrokenPipeError, ConnectionResetError)) or message == "JSON-RPC process closed":
        return _AgyError("agy_process_closed", message)
    if isinstance(err, FileNotFoundError):
        return _AgyError("agy_missing", message)
    lowered = message.lower()
    if "resource_exhausted" in lowered or "quota" in lowered:
        return _AgyError("agy_quota_exhausted", message)
    if (isinstance(err, JsonRpcError) and err.code == -32000
            or any(hint in lowered for hint in ("auth required", "authentication required", "not logged in", "unauthenticated"))):
        return _AgyError("agy_auth_required", "请先在终端运行 agy acp --login")
    return _AgyError("agy_error", message)


async def _call_acp(
    proc: StdioJsonRpcProcess, method: str, params: dict[str, Any], *, timeout: float | None = 60.0,
) -> Any:
    try:
        return await proc.call(method, params, timeout=timeout)
    except Exception as err:
        raise _classify_error(err) from err


@dataclass
class _Session:
    cwd: Path
    worktree_path: str | None = None
    title: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    has_history: bool = False
    model: str | None = None
    effort: str | None = None
    families: list[dict[str, str]] = field(default_factory=list)
    efforts: list[str] = field(default_factory=list)
    context: dict[str, Any] | None = None

    def runtime_fields(self) -> dict[str, str | None]:
        return {"currentModel": self.model, "currentEffort": self.effort}

    def remember_runtime(self, state: dict[str, Any]) -> None:
        self.model = state["currentFamily"] or self.model
        self.effort = state["currentEffort"] or self.effort
        self.families = state["families"] or self.families
        self.efforts = state["efforts"] or self.efforts


@dataclass
class _PendingForm:
    options: frozenset[str]
    answer: asyncio.Future[str | None]


@dataclass
class _Turn:
    request_id: str
    emit: EventEmitter
    approve: ApprovalCallback
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    todo_calls: set[str] = field(default_factory=set)
    forms: dict[str, _PendingForm] = field(default_factory=dict)
    approval_requests: set[int | str] = field(default_factory=set)
    proc: StdioJsonRpcProcess | None = None
    cancel_requested: bool = False


def _append_chunk(history: list[dict[str, Any]], role: str, text: str) -> None:
    if history and history[-1]["role"] == role:
        history[-1]["text"] += text
    else:
        history.append({"role": role, "text": text})


@dataclass
class _HistoryReplay:
    messages: list[dict[str, Any]] = field(default_factory=list)
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)

    def assistant(self) -> dict[str, Any]:
        if not self.messages or self.messages[-1]["role"] != "assistant":
            self.messages.append({"role": "assistant", "text": "", "parts": []})
        return self.messages[-1]

    def record(self, update: dict[str, Any], kind: str | None, text: Any) -> None:
        if kind in ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk"):
            if not isinstance(text, str) or not text:
                return
            if kind == "user_message_chunk":
                self.tools.clear()
                _append_chunk(self.messages, "user", text)
                return
            message = self.assistant()
            part_type = "thought" if kind == "agent_thought_chunk" else "text"
            message[part_type] = message.get(part_type, "") + text
            parts = message["parts"]
            if parts and parts[-1]["type"] == part_type:
                parts[-1]["text"] += text
            else:
                parts.append({"type": part_type, "text": text})
        elif kind in ("tool_call", "tool_call_update"):
            self.record_tool(update, is_start=kind == "tool_call")

    def record_tool(self, update: dict[str, Any], *, is_start: bool) -> None:
        tool = normalize_tool_call(update) if is_start else normalize_tool_update(update)
        call_id = tool["callId"]
        if not isinstance(call_id, str) or not call_id:
            return
        call = self.tools.get(call_id)
        if call is None:
            call = {"callId": call_id, "name": "tool", "input": None, "status": "running", "durationMs": None}
            self.tools[call_id] = call
            message = self.assistant()
            message.setdefault("toolCalls", []).append(call)
            message["parts"].append({"type": "tool", "callId": call_id})

        tool["toolKind"] = tool.pop("kind")
        if update.get("status") is None:
            tool.pop("status")
        call.update({key: value for key, value in tool.items() if value is not None})
        for key in ("locations", "error", "startedAt", "durationMs"):
            if update.get(key) is not None:
                call[key] = update[key]
        if (diff := extract_diff_content(update.get("content"))) is not None:
            call["detail"] = diff

    def finish(self) -> list[dict[str, Any]]:
        for message in self.messages:
            if "thought" not in message and "toolCalls" not in message:
                message.pop("parts", None)
        return self.messages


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
        quotaCommand: str = "",
        env: dict[str, str] | None = None,
    ) -> None:
        self.allowed_roots = allowed_roots
        self.command = command or "agy"
        self._quota_command = quotaCommand or self.command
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
        self._quota_lock = asyncio.Lock()
        self._quota_cache: tuple[float, dict[str, Any]] | None = None
        self._session_capabilities: set[str] = set()
        self._sessions: dict[str, _Session] = {}
        self._loaded_sessions: set[str] = set()
        self._replays: dict[str, _HistoryReplay] = {}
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

    async def read_subscription_quota(self, *, refresh: bool = False) -> dict[str, Any]:
        async with self._quota_lock:
            if refresh:
                self._quota_cache = None
            if self._quota_cache and time.monotonic() - self._quota_cache[0] < 60:
                return self._quota_cache[1]

            result = {"status": "unavailable", "checkedAt": None, "windows": []}
            try:
                completed = await asyncio.to_thread(
                    subprocess.run, [self._quota_command, "-p=/quota", "--output-format", "json"],
                    env=self._child_env(), capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                    stdin=subprocess.DEVNULL,
                )
            except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
                pass
            else:
                if completed.returncode == 0:
                    for line in reversed(completed.stdout.splitlines()):
                        try:
                            payload = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(payload, dict):
                            result = {**parse_quota_payload(payload), "checkedAt": int(time.time())}
                        break
            self._quota_cache = (time.monotonic(), result)
            return result

    async def refresh_subscription_quota(self) -> dict[str, Any]:
        return await self.read_subscription_quota(refresh=True)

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
                try:
                    await proc.start()
                except OSError as err:
                    raise _classify_error(err) from err
                result = await _call_acp(proc, "initialize", {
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
            result = await _call_acp(proc, "session/list", params) or {}
            for row in result.get("sessions") or []:
                if not isinstance(row, dict):
                    continue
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

    async def _find_session(self, proc: StdioJsonRpcProcess, sid: str) -> _Session | None:
        if (session := self._sessions.get(sid)) is not None:
            return session
        async for row in self._session_rows(proc):
            if row["sessionId"] == sid:
                return self._sessions[sid]
        return None

    async def _load_session(self, proc: StdioJsonRpcProcess, sid: str, session: _Session) -> dict[str, Any]:
        replay = self._replays[sid] = _HistoryReplay()
        try:
            result = await _call_acp(proc, "session/load", {"sessionId": sid, "cwd": str(session.cwd), "mcpServers": []})
        finally:
            self._replays.pop(sid, None)
        session.history = replay.finish()
        session.has_history = True
        self._loaded_sessions.add(sid)
        return result or {}

    async def _resume_session(self, proc: StdioJsonRpcProcess, sid: str, session: _Session) -> dict[str, Any]:
        if "resume" in self._session_capabilities:
            result = await _call_acp(proc, "session/resume", {"sessionId": sid, "cwd": str(session.cwd)})
            self._loaded_sessions.add(sid)
            return result or {}
        if "load" in self._session_capabilities:
            return await self._load_session(proc, sid, session)
        raise _AgyError("agy_error", "当前 Antigravity ACP 不支持恢复会话")

    async def _new_session(self, proc: StdioJsonRpcProcess, session: _Session) -> str:
        result = await _call_acp(proc, "session/new", {"cwd": str(session.cwd), "mcpServers": []}) or {}
        sid = result.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise _AgyError("agy_error", "Antigravity 未返回会话 ID")
        session.remember_runtime(parse_model_state(result))
        session.has_history = True
        self._loaded_sessions.add(sid)
        self._sessions[sid] = session
        return sid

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
                        result = await self._load_session(proc, sid, session)
                    else:
                        result = await self._resume_session(proc, sid, session)
                    session.remember_runtime(parse_model_state(result))
                    self._sessions[sid] = session
                else:
                    sid = await self._new_session(proc, session)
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
                    session = await self._find_session(proc, session_id)
                if session is not None and not session.has_history and "load" in self._session_capabilities:
                    result = await self._load_session(proc, session_id, session)
                    session.remember_runtime(parse_model_state(result))
            return deepcopy(session.history[-limit:]) if session else []

    async def get_context_usage(self, *, session_id: str) -> dict[str, Any] | None:
        session = self._sessions.get(session_id)
        return session.context.copy() if session and session.context is not None else None

    async def list_models(self) -> list[dict[str, Any]]:
        async with self._session_lock:
            proc = await self._ensure_acp()
            loaded = [item for sid, item in self._sessions.items() if sid in self._loaded_sessions]
            session = next((item for item in loaded if item.families), loaded[0] if loaded else None)
            if session is None and self._session_capabilities & {"resume", "load"}:
                sid = next((sid for sid in self._sessions if sid not in self._turns), None)
                if sid is None:
                    async for row in self._session_rows(proc):
                        sid = row["sessionId"]
                        if sid not in self._turns:
                            break
                if sid is not None and sid not in self._turns:
                    session = self._sessions[sid]
                    result = await self._resume_session(proc, sid, session)
                    session.remember_runtime(parse_model_state(result))
            if session is None:
                session = _Session(self.allowed_roots[0])
                await self._new_session(proc, session)
            return [{"id": family["id"], "label": family["label"], "provider": self.provider,
                     "efforts": session.efforts.copy(),
                     "defaultEffort": session.effort if family["id"] == session.model else None}
                    for family in session.families]

    def session_model_fields(self, session_id: str) -> dict[str, Any]:
        session = self._sessions.get(session_id)
        return {"currentModel": session.model} if session and session.model is not None else {}

    def session_effort_fields(self, session_id: str) -> dict[str, Any]:
        session = self._sessions.get(session_id)
        return {"currentEffort": session.effort} if session and session.effort is not None else {}

    async def set_session_model(self, *, session_id: str, model_id: str) -> dict[str, Any]:
        async with self._session_lock:
            proc, session = await self._session_for_mutation(session_id)
            await self._set_model(proc, session_id, session, model_id)
            return self.session_model_fields(session_id)

    async def set_session_effort(self, *, session_id: str, effort: str) -> dict[str, Any]:
        async with self._session_lock:
            proc, session = await self._session_for_mutation(session_id)
            await self._set_effort(proc, session_id, session, effort)
            return self.session_effort_fields(session_id)

    async def _session_for_mutation(self, sid: str) -> tuple[StdioJsonRpcProcess, _Session]:
        if sid in self._turns:
            raise ValueError("当前会话已有任务运行中")
        proc = await self._ensure_acp()
        session = await self._find_session(proc, sid)
        if session is None:
            raise ValueError(f"未知 Antigravity 会话：{sid}")
        if sid not in self._loaded_sessions:
            result = await self._resume_session(proc, sid, session)
            session.remember_runtime(parse_model_state(result))
        return proc, session

    async def _set_model(
        self, proc: StdioJsonRpcProcess, sid: str, session: _Session, model_id: str,
    ) -> None:
        family, _ = split_tier(model_id, session.families, session.efforts)
        if family is None:
            raise ValueError(f"该账号不可用的 Antigravity 模型：{model_id}")
        result = await _call_acp(proc, "session/set_model", {"sessionId": sid, "modelId": family}) or {}
        if not result:
            result = await self._resume_session(proc, sid, session)
        state = parse_model_state(result)
        configs = model_config_options(result)
        current = configs.get("model", {}).get("currentValue") or state["currentFamily"]
        if current != family:
            raise ValueError(f"Antigravity 未确认切换至模型：{family}")
        state["currentFamily"] = current
        state["currentEffort"] = configs.get("thought_level", {}).get("currentValue") or state["currentEffort"]
        session.remember_runtime(state)

    async def _set_effort(
        self, proc: StdioJsonRpcProcess, sid: str, session: _Session, effort: str,
    ) -> None:
        effort = effort.strip().lower()
        if effort not in session.efforts:
            raise ValueError(f"该账号不可用的 Antigravity 思考档位：{effort}")
        result = await _call_acp(proc, "session/set_config_option", {
            "sessionId": sid, "configId": "thought_level", "value": effort,
        }) or {}
        configs = model_config_options(result)
        current = configs.get("thought_level", {}).get("currentValue")
        if not current:
            result = await self._resume_session(proc, sid, session)
            configs = model_config_options(result)
            current = configs.get("thought_level", {}).get("currentValue")
        if not current:
            raise ValueError("Antigravity 未返回当前思考档位")
        state = parse_model_state(result)
        state["currentFamily"] = configs.get("model", {}).get("currentValue") or state["currentFamily"]
        state["currentEffort"] = current
        session.remember_runtime(state)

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
            raise _AgyError("agy_prompt_too_large")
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
                    result = await self._resume_session(proc, sid, session)
                    session.remember_runtime(parse_model_state(result))
                if model := (options or {}).get("model"):
                    await self._set_model(proc, sid, session, model)
                if effort := (options or {}).get("effort"):
                    await self._set_effort(proc, sid, session, effort)
            await emit({"type": "Accepted", **frame, **session.runtime_fields()})
            if turn.cancel_requested:
                result = {"stopReason": "cancelled"}
            else:
                session.history.append({"role": "user", "text": text})
                turn.proc = proc
                result = await _call_acp(proc, "session/prompt", {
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
            failure = err if isinstance(err, _AgyError) else _classify_error(err)
            terminal = {"type": "Failed", "code": failure.code, "message": failure.message}
        finally:
            self._turns.pop(sid, None)
            if proc is not None:
                for request in turn.approval_requests:
                    proc.cancel_server_request(request)
            for form_id, form in tuple(turn.forms.items()):
                if not form.answer.done() or form.answer.cancelled():
                    form.answer.cancel()
                    await emit({"type": "FormResolved", "formId": form_id, "cancelled": True, **frame})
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
        update = params.get("update")
        if not isinstance(sid, str) or not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else None
        if (replay := self._replays.get(sid)) is not None:
            replay.record(update, kind, text)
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
        elif kind == "plan" and isinstance(entries := update.get("entries"), list):
            todo = build_todo_updated_event(session_id=sid, items=entries)
            await turn.emit({**todo, **frame})
        elif kind == "usage_update" and "used" in update:
            session.context = {"usedTokens": safe_token_int(update["used"]),
                               "capacityTokens": safe_token_int(update.get("size")), "source": "reported"}
            await turn.emit({"type": "ContextUsage", "contextUsage": session.context.copy(),
                             **session.runtime_fields(), **frame})

    async def _emit_tool(self, turn: _Turn, frame: dict[str, Any], update: dict[str, Any]) -> None:
        is_start = update["sessionUpdate"] == "tool_call"
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        if call_id in turn.todo_calls:
            return
        if is_start and update.get("title") == "Run update_steps" and update.get("kind") in (None, "", "other"):
            turn.todo_calls.add(call_id)
            if (items := update_steps_items(update.get("rawInput"))) is not None:
                await turn.emit({"type": "TodoUpdated", "items": items, **frame})
            return
        tool = normalize_tool_call(update) if is_start else normalize_tool_update(update)
        previous = turn.tools.get(call_id, {})
        if is_start:
            tool["status"] = "running"
        elif update.get("status") is None:
            tool["status"] = previous.get("status", "running")
        tool = {**previous, **{key: value for key, value in tool.items() if value is not None}}
        if "locations" in update:
            tool["locations"] = update["locations"]
        if (diff := extract_diff_content(update.get("content"))) is not None:
            tool["detail"] = diff
        turn.tools[call_id] = tool

        output, diff = tool.get("output"), tool.get("detail")
        # The tool card shows output in preference to detail when both are present.
        if diff and diff not in (output or ""):
            output = f"{output}\n\n{diff}" if output else diff
        event = build_tool_call_update(
            session_id=frame["sessionId"], call_id=call_id, name=tool.get("name"), title=tool.get("title"),
            status=tool["status"], tool_kind=tool.get("kind"), tool_input=tool.get("input"),
            output=output,
        )
        if "locations" in tool:
            event["locations"] = tool["locations"]
        if diff is not None:
            event["detail"] = diff
        if is_start:
            await turn.emit({**event, **frame, "type": "ToolCall"})
        await turn.emit({**event, **frame})

    async def _on_acp_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        sid = params.get("sessionId")
        if method == "session/request_permission":
            return await self._request_permission(sid, params) if isinstance(sid, str) else _CANCELLED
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
        if method == "fs/write_text_file":
            raise JsonRpcServerError(-32601, "Antigravity ACP file writes are disabled")
        raise JsonRpcServerError(-32601, f"Unsupported ACP method: {method}")

    async def _request_permission(self, sid: str, params: dict[str, Any]) -> dict[str, Any]:
        turn = self._turns.get(sid)
        tool = params.get("toolCall")
        call_id = tool.get("toolCallId") if isinstance(tool, dict) else None
        if turn is None or turn.proc is None or turn.cancel_requested or not isinstance(call_id, str) or not call_id:
            return _CANCELLED
        raw_options = params.get("options")
        if not isinstance(raw_options, list):
            return _CANCELLED
        options = [
            option for option in raw_options
            if isinstance(option, dict) and isinstance(option.get("optionId"), str) and option["optionId"]
        ]
        request = server_request_id.get()
        if request is not None:
            turn.approval_requests.add(request)
        try:
            if call_id.startswith("interaction_"):
                chosen = await self._request_form(sid, turn, call_id, tool.get("title"), options)
            else:
                chosen = await self._approve_tool(sid, turn, call_id, tool, options)
        finally:
            turn.approval_requests.discard(request)
        if chosen:
            return {"outcome": {"outcome": "selected", "optionId": chosen}}
        return _CANCELLED

    async def _approve_tool(
        self, sid: str, turn: _Turn, call_id: str, tool: dict[str, Any], options: list[dict[str, Any]],
    ) -> str | None:
        execute = tool.get("kind") == "execute"
        raw_input = tool.get("rawInput")
        command = raw_input.get("CommandLine") if execute and isinstance(raw_input, dict) else None
        command = str(command or tool.get("title") or "Antigravity tool action")
        always = next((option for option in options if option.get("kind") == "allow_always"), {})
        meta = always.get("_meta")
        warning = meta.get("agy.security.warning") if isinstance(meta, dict) else None
        if isinstance(warning, str) and warning:
            command += f"\n{warning}"
        try:
            async with asyncio.timeout(300):
                decision = await turn.approve(sid, call_id, command, "high" if execute else "medium")
        except TimeoutError:
            decision = "deny"
        return permission_option_id(options, decision)

    async def _request_form(
        self, sid: str, turn: _Turn, form_id: str, title: str | None, options: list[dict[str, Any]],
    ) -> str | None:
        if not options or form_id in turn.forms:
            return None
        answer = asyncio.get_running_loop().create_future()
        turn.forms[form_id] = _PendingForm(frozenset(option["optionId"] for option in options), answer)
        await turn.emit({
            "type": "FormRequest", "sessionId": sid, "runId": turn.request_id, "requestId": turn.request_id,
            "provider": self.provider, "formId": form_id, "title": title,
            "fields": [{"key": "choice", "type": "string", "options": [
                {"value": option["optionId"], "label": option.get("name") or option["optionId"]}
                for option in options
            ]}],
        })
        selected = await answer
        turn.forms.pop(form_id, None)
        return selected

    async def reply_form(
        self, *, session_id: str, form_id: str, answer: dict[str, Any] | None = None, cancel: bool = False,
    ) -> dict[str, Any]:
        turn = self._turns.get(session_id)
        form = turn.forms.get(form_id) if turn else None
        if form is None or form.answer.done():
            raise ValueError("Antigravity 表单已关闭或不存在")
        choice = (answer or {}).get("choice")
        selected = choice if not cancel and isinstance(choice, str) and choice in form.options else None
        form.answer.set_result(selected)
        return {"sessionId": session_id, "formId": form_id, "cancelled": selected is None}
