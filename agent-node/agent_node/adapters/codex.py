"""OpenAI Codex CLI 适配器：通过 `codex app-server` 双向 JSON-RPC 驱动，强制人工审批。"""

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
from uuid import uuid4

from ..config import ensure_allowed_path
from ..metrics import MetricsRegistry
from ..policy import DeploymentPolicy
from .base import (
    AdapterProbe,
    AgentAdapter,
    ApprovalCallback,
    EventEmitter,
    build_todo_updated_event,
    build_token_usage_event,
    build_tool_call_update,
    compaction_frame,
    compaction_record,
    extract_usage_counts,
    merge_prompt_with_attachments,
    prepare_session_dir,
    probe_cli_binary,
    safe_token_int,
)
from .codex_server_requests import (
    APPROVAL_METHODS,
    MCP_ELICITATION,
    USER_INPUT,
    UnsupportedServerRequest,
    build_response,
)
from .jsonrpc import JsonRpcError, StdioJsonRpcProcess, server_request_id

logger = logging.getLogger(__name__)

MIN_CODEX_VERSION = (0, 149, 0)
SETTLED_TURN_LIMIT = 50
SETTLED_TURN_TTL_SECONDS = 30 * 60


def _is_context_compaction(item: dict[str, Any]) -> bool:
    return str(item.get("type") or "").lower() == "contextcompaction"


def _parse_codex_version(text: str) -> tuple[int, int, int] | None:
    match = re.match(r"\s*(?:codex-cli\s+)?([0-9]+)\.([0-9]+)\.([0-9]+)(?=$|[\s+-])", text)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


@dataclass
class ActiveTurn:
    request_id: str
    model: str
    emit: EventEmitter
    approve: ApprovalCallback
    done: asyncio.Future[None]
    run_id: str = ""
    ready: bool = False
    usage_seen: bool = False
    last_error: str | None = None
    early: deque[tuple[str, dict[str, Any]]] = field(default_factory=deque)
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    approvals: dict[int | str, asyncio.Task[Any]] = field(default_factory=dict)
    reasoning_summary_ids: set[str] = field(default_factory=set)
    reasoning_text_ids: set[str] = field(default_factory=set)
    retain_late_events: bool = True

    def cancel_approvals(self) -> None:
        for task in self.approvals.values():
            task.cancel()
        self.approvals.clear()


@dataclass
class SettledTurn:
    run_id: str
    request_id: str
    emit: EventEmitter
    completed_at: float
    last_frame_at: float
    model: str
    usage_seen: bool
    tools: dict[str, dict[str, Any]]
    reasoning_summary_ids: set[str]
    reasoning_text_ids: set[str]


def _map_plan_status(raw: Any) -> str:
    val = str(raw or "").strip().lower().replace("-", "_")
    if val in ("completed", "done"):
        return "completed"
    if val in ("in_progress", "inprogress", "running", "active"):
        return "in_progress"
    if val in ("cancelled", "canceled", "skipped"):
        return "cancelled"
    return "pending"


def _parse_unified_diff_text(diff_text: str) -> dict[str, Any]:
    """将 Codex `turn/diff/updated` 返回的统一 diff 文本解析为结构化文件差异摘要（与 workspace_tools 格式对齐）。"""
    files: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    total_add = 0
    total_del = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur is not None:
                cur["patch"] = "\n".join(cur.pop("_lines"))
                files.append(cur)
            parts = line.split(" b/", 1)
            path = parts[1].strip() if len(parts) == 2 else line[11:].strip()
            cur = {"path": path, "status": "M", "additions": 0, "deletions": 0, "_lines": [line]}
        elif cur is not None:
            cur["_lines"].append(line)
            if line.startswith("new file mode"):
                cur["status"] = "A"
            elif line.startswith("deleted file mode"):
                cur["status"] = "D"
            elif line.startswith("+") and not line.startswith("+++"):
                cur["additions"] += 1
                total_add += 1
            elif line.startswith("-") and not line.startswith("---"):
                cur["deletions"] += 1
                total_del += 1
    if cur is not None:
        cur["patch"] = "\n".join(cur.pop("_lines"))
        files.append(cur)
    return {
        "files": files,
        "summary": {"filesChanged": len(files), "additions": total_add, "deletions": total_del},
        "isGitRepo": True,
    }


def _diff_snapshot_from_patch(changes: list[dict[str, Any]]) -> dict[str, Any]:
    status_by_kind = {"add": "A", "delete": "D", "update": "M"}
    files = []
    total_add = 0
    total_del = 0
    for change in changes:
        kind = change.get("kind")
        if isinstance(kind, dict):
            kind = kind.get("type")
        patch = change["diff"]
        lines = patch.splitlines()
        additions = sum(line.startswith("+") and not line.startswith("+++") for line in lines)
        deletions = sum(line.startswith("-") and not line.startswith("---") for line in lines)
        files.append({
            "path": change["path"],
            "status": status_by_kind.get(str(kind), "M"),
            "additions": additions,
            "deletions": deletions,
            "patch": patch,
        })
        total_add += additions
        total_del += deletions
    return {"files": files, "additions": total_add, "deletions": total_del}


def _quota_windows(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return []
    primary = raw.get("rateLimits")
    buckets = raw.get("rateLimitsByLimitId")
    by_id = {}
    if isinstance(primary, dict):
        key = primary.get("limitId")
        by_id[key if isinstance(key, str) and key else "codex"] = primary
    if isinstance(buckets, dict):
        by_id.update((key, value) for key, value in buckets.items() if isinstance(value, dict))
    windows = []
    for key, bucket in list(by_id.items())[:8]:
        name = bucket.get("limitName")
        group = name.strip() if isinstance(name, str) and name.strip() else ("Codex" if key == "codex" else key)
        for kind in ("primary", "secondary"):
            item = bucket.get(kind)
            if not isinstance(item, dict):
                continue
            used = item.get("usedPercent")
            if type(used) not in (int, float) or not 0 <= used <= 100:
                continue
            duration = item.get("windowDurationMins")
            resets_at = item.get("resetsAt")
            windows.append({
                "group": group[:100], "kind": kind, "remainingPercent": 100 - used,
                "windowMinutes": duration if type(duration) is int and 0 < duration <= 1_000_000 else None,
                "resetsAt": resets_at if type(resets_at) is int and 0 < resets_at <= 253402300799 else None,
            })
    return windows


def _turn_defaults(response: dict[str, Any] | None) -> dict[str, Any]:
    return {
        param: response[field] for param, field in (
            ("model", "model"), ("effort", "reasoningEffort"), ("sandboxPolicy", "sandbox"),
            ("approvalPolicy", "approvalPolicy"),
        ) if response and response.get(field) is not None
    }


def _read_rollout_messages(path: Path, session_id: str, limit: int) -> list[dict[str, Any]]:
    """Read chat events when the app server cannot hydrate history from its thread store."""
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        # Codex can return a rollout path before the first message materializes it.
        return []
    with stream:
        first_line = stream.readline()
        if not first_line:
            return []
        first = json.loads(first_line)
        if first.get("type") != "session_meta" or first.get("payload", {}).get("id") != session_id:
            raise ValueError("Codex 历史文件与会话 ID 不匹配")

        turns: deque[list[dict[str, Any]]] = deque(maxlen=limit)
        items: list[dict[str, Any]] = []
        legacy: list[dict[str, Any]] = []

        def finish_turn() -> None:
            if items or legacy:
                turns.append(list(items or legacy))
            items.clear()
            legacy.clear()

        for line in stream:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # A live rollout can end with a partially written record.
                continue
            if record.get("type") != "event_msg":
                continue
            event = record.get("payload") or {}
            kind = event.get("type")
            if kind in ("task_started", "turn_started"):
                finish_turn()
            elif kind == "thread_rolled_back":
                finish_turn()
                for _ in range(min(len(turns), max(0, int(event.get("num_turns") or 0)))):
                    turns.pop()
            elif kind == "item_completed":
                item = event.get("item") or {}
                if item.get("type") == "UserMessage":
                    text = "".join(p.get("text", "") for p in item.get("content") or [] if isinstance(p, dict))
                    items.append({"role": "user", "text": text})
                elif item.get("type") == "AgentMessage":
                    text = "".join(p.get("text", "") for p in item.get("content") or [] if isinstance(p, dict))
                    if text:
                        items.append({"role": "assistant", "text": text})
                elif _is_context_compaction(item) and item.get("id"):
                    items.append(compaction_record(str(item["id"]), at=0))
            elif kind in ("user_message", "agent_message") and isinstance(event.get("message"), str):
                role = "user" if kind == "user_message" else "assistant"
                legacy.append({"role": role, "text": event["message"]})
        finish_turn()
    return [message for turn in turns for message in turn][-limit:]


class CodexAdapter(AgentAdapter):
    provider = "codex"

    def __init__(
        self,
        allowed_roots: tuple[Path, ...],
        *,
        command: str = "codex",
        policy: DeploymentPolicy | None = None,
    ) -> None:
        self.allowed_roots = allowed_roots
        self.command = command
        self.policy = policy if policy is not None else DeploymentPolicy.from_env()
        self.metrics = MetricsRegistry()
        self._proc: StdioJsonRpcProcess | None = None
        self._defaults: dict[str, dict[str, Any]] = {}
        self._turns: dict[str, ActiveTurn] = {}
        self._settled_turns: OrderedDict[tuple[str, str], SettledTurn] = OrderedDict()
        self._compactions: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._seen_compactions: set[str] = set()
        self.on_external_compaction: EventEmitter | None = None
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._quota_lock = asyncio.Lock()
        self._quota_cache: tuple[float, dict[str, Any]] | None = None

    async def _ensure_proc(self) -> StdioJsonRpcProcess:
        async with self._init_lock:
            if self._proc is not None and self._proc.started and not self._proc.is_alive():
                await self._proc.stop()
                self._proc = None
            if self._proc is None:
                self._proc = StdioJsonRpcProcess(
                    [self.command, "app-server"],
                    cwd=self.allowed_roots[0],
                    on_notification=self._on_notification,
                    on_request=self._on_server_request,
                    auto_start=False,
                )
            if await self._proc.start():
                self._initialized = False
            if not self._initialized:
                try:
                    await self._proc.call(
                        "initialize",
                        {
                            "clientInfo": {"name": "studiolo-agent-node", "version": "0.9.18"},
                            "capabilities": {"experimentalApi": True},
                        },
                        timeout=30.0,
                    )
                except TimeoutError as err:
                    try:
                        await self._proc.stop()
                    finally:
                        self._proc = None
                        self._initialized = False
                    raise RuntimeError("Codex app-server initialize timed out") from err
                except JsonRpcError as err:
                    if "already initialized" not in err.message.lower():
                        raise
                await self._proc.notify("initialized")
                self._initialized = True
            return self._proc

    async def close(self) -> None:
        async with self._init_lock:
            self._settled_turns.clear()
            for turn in self._turns.values():
                turn.retain_late_events = False
            if self._proc is not None:
                await self._proc.stop()
                self._proc = None
                self._initialized = False

    async def probe(self) -> AdapterProbe:
        probe = probe_cli_binary(
            self.provider,
            self.command,
            ("chat", "history", "approval", "worktree", "models", "read-only", "files", "diff",
             "checkpoints", "todos", "subscription-quota", "context-compact", "steer", "mcp"),
        )
        if not self.policy.codex_app_server_allowed():
            return replace(probe, status="unavailable")
        version = _parse_codex_version(probe.version)
        if version is not None and version < MIN_CODEX_VERSION:
            return replace(probe, status="unavailable")
        return probe

    async def read_subscription_quota(self) -> dict[str, Any]:
        async with self._quota_lock:
            if self._quota_cache and time.monotonic() - self._quota_cache[0] < 60:
                return self._quota_cache[1]
            try:
                async with asyncio.timeout(8):
                    proc = await self._ensure_proc()
                    raw = await proc.call("account/rateLimits/read", timeout=6)
                windows = _quota_windows(raw)
            except (OSError, RuntimeError, TimeoutError):
                windows = []
                status = "unavailable"
            else:
                status = "ready" if windows else "no_data"
            result = {"status": status, "windows": windows, "checkedAt": int(time.time())}
            self._quota_cache = (time.monotonic(), result)
            return result

    async def _read_account_rpc(self, method: str) -> dict[str, Any] | None:
        try:
            proc = await self._ensure_proc()
            result = await proc.call(method, {}, timeout=10)
        except JsonRpcError as err:
            if err.code != -32601:
                raise
            return None
        except TimeoutError:
            return None
        return result if isinstance(result, dict) else None

    async def read_account(self) -> dict[str, Any] | None:
        result = await self._read_account_rpc("account/read")
        account = result.get("account") if result is not None else None
        if not isinstance(account, dict):
            return None
        snapshot = {key: account.get(key) for key in ("type", "email", "planType", "workspaceName")}
        if any(value is not None and not isinstance(value, str) for value in snapshot.values()):
            return None
        return snapshot

    async def read_usage(self) -> dict[str, Any] | None:
        result = await self._read_account_rpc("account/usage/read")
        if result is None or not isinstance(result.get("summary"), dict):
            return None
        fields = ("lifetimeTokens", "peakDailyTokens", "longestRunningTurnSec",
                  "currentStreakDays", "longestStreakDays")
        summary = {key: result["summary"][key] for key in fields if key in result["summary"]}
        if any(value is not None and type(value) is not int for value in summary.values()):
            return None

        buckets = result.get("dailyUsageBuckets")
        if buckets is None:
            buckets = []
        if not isinstance(buckets, list):
            return None
        daily = []
        for bucket in buckets[-90:]:
            if not isinstance(bucket, dict):
                return None
            date, tokens = bucket.get("startDate"), bucket.get("tokens")
            if not isinstance(date, str) or type(tokens) is not int:
                return None
            daily.append({"date": date, "tokens": tokens})
        return {"summary": summary, "daily": daily}

    async def list_models(self) -> list[dict[str, Any]]:
        proc = await self._ensure_proc()
        result = await proc.call("model/list", {"limit": 100})
        return [{"id": row["model"], "label": row.get("displayName") or row["model"],
                 "efforts": [e["reasoningEffort"] for e in row.get("supportedReasoningEfforts", [])]}
                for row in result.get("data", []) if row.get("model") and not row.get("hidden")]

    async def list_skills(
        self, *, cwds: list[str] | None = None, force_reload: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            proc = await self._ensure_proc()
            result = await proc.call("skills/list", {"cwds": cwds or [], "forceReload": force_reload}, timeout=15)
        except JsonRpcError as err:
            if err.code != -32601:
                raise
            logger.debug("Codex skills/list is not supported")
            return []
        except TimeoutError:
            logger.debug("Codex skills/list timed out")
            return []

        groups = result.get("data") if isinstance(result, dict) else None
        if not isinstance(groups, list):
            return []

        skills: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("skills"), list):
                continue
            cwd = group.get("cwd", "")
            for row in group["skills"]:
                if not isinstance(row, dict):
                    continue
                name = row.get("name")
                if not isinstance(name, str) or not name:
                    continue
                path = row.get("path")
                interface = row.get("interface")
                display_name = interface.get("displayName") if isinstance(interface, dict) else None
                skills.append({
                    "id": path or f"{cwd}:{name}",
                    "name": name,
                    "title": display_name or name,
                    "description": row.get("description"),
                    "source": row.get("scope") or "user",
                    "path": path,
                    "enabled": bool(row.get("enabled")),
                    "pluginId": row.get("pluginId"),
                    "cwd": cwd,
                })
        return skills

    async def read_config(self) -> dict[str, Any] | None:
        try:
            proc = await self._ensure_proc()
            result = await proc.call("config/read", {}, timeout=15)
        except JsonRpcError as err:
            if err.code != -32601:
                raise
            return None
        except TimeoutError:
            return None

        if not isinstance(result, dict) or "config" not in result:
            return None
        return {"config": result["config"], "layers": result.get("layers", [])}

    async def list_mcp_servers(self) -> list[dict[str, Any]]:
        try:
            proc = await self._ensure_proc()
            result = await proc.call("mcpServerStatus/list", {"detail": "full"}, timeout=10)
            if not isinstance(result, dict):
                logger.debug("Codex MCP status response is not an object")
                return []
            data = result.get("data", [])
            if not isinstance(data, list):
                return []

            servers: list[dict[str, Any]] = []
            for row in data:
                if not isinstance(row, dict):
                    continue
                name = row.get("name") or row.get("serverName")
                if not isinstance(name, str) or not name:
                    continue

                tools = row.get("tools")
                status = row.get("runtimeStatus")
                if not isinstance(status, str) or not status:
                    status = "available" if tools or row.get("resources") else "unknown"
                server: dict[str, Any] = {"name": name, "status": status}
                if isinstance(tools, dict):
                    server["tools"] = sorted(tools)
                elif isinstance(tools, list):
                    server["tools"] = [tool for tool in tools if isinstance(tool, str)]

                error = row.get("toolsError")
                if isinstance(error, str):
                    server["error"] = error
                elif isinstance(error, dict):
                    server["error"] = json.dumps(error, ensure_ascii=False)[:300]
                servers.append(server)
            return servers
        except Exception:
            logger.debug("Codex MCP status lookup failed", exc_info=True)
            return []

    async def list_sessions(self, *, page: int = 1, limit: int = 30) -> list[dict[str, Any]]:
        proc = await self._ensure_proc()
        res = await proc.call("thread/list", {"limit": limit})
        threads = res.get("data", []) if isinstance(res, dict) else []
        return [
            {
                "sessionId": t.get("id"),
                "provider": self.provider,
                "title": t.get("name") or t.get("preview") or t.get("id"),
                "cwd": t.get("cwd", ""),
                "branch": (t.get("gitInfo") or {}).get("branch"),
                "updatedAt": t.get("updatedAt"),
            }
            for t in threads
            if isinstance(t, dict) and t.get("id")
        ]

    async def open_session(
        self,
        *,
        cwd: str,
        session_id: str | None = None,
        use_worktree: bool = False,
    ) -> dict[str, Any]:
        sid_seed = session_id or f"codex-{uuid4().hex[:8]}"
        eff_cwd, wt_path = prepare_session_dir(
            cwd, self.allowed_roots, session_id=sid_seed, use_worktree=use_worktree
        )
        proc = await self._ensure_proc()
        if session_id:
            res = await self._resume_thread(proc, session_id, eff_cwd)
        else:
            res = await proc.call("thread/start", {"cwd": str(eff_cwd), "approvalPolicy": "on-request"})
        thread = (res or {}).get("thread") or {}
        tid = str(thread.get("id") or sid_seed)
        self._defaults[tid] = _turn_defaults(res)
        return {
            "sessionId": tid,
            "provider": self.provider,
            "cwd": str(eff_cwd),
            "worktreePath": wt_path,
            "title": thread.get("preview") or f"Codex ({eff_cwd.name})",
        }

    supports_orch_worktree = True

    @staticmethod
    def _check_orch_thread(response: dict, cwd: Path, session_id: str | None = None) -> str:
        thread = (response or {}).get("thread") or {}
        sid, actual_cwd = thread.get("id"), thread.get("cwd")
        if (not isinstance(sid, str) or not sid or (session_id is not None and sid != session_id)
                or not isinstance(actual_cwd, str) or not Path(actual_cwd).is_absolute()
                or Path(actual_cwd).resolve() != cwd):
            raise RuntimeError("Codex did not attest the requested worktree")
        return sid

    async def open_orch_session(self, *, cwd: str) -> dict[str, Any]:
        checkout = ensure_allowed_path(cwd, self.allowed_roots)
        proc = await self._ensure_proc()
        result = await proc.call("thread/start", {"cwd": str(checkout), "approvalPolicy": "on-request"})
        sid = self._check_orch_thread(result, checkout)
        self._defaults[sid] = _turn_defaults(result)
        return {"sessionId": sid, "provider": self.provider, "cwd": str(checkout)}

    async def fork_session(
        self, *, session_id: str, last_turn_id: str | None = None, name: str | None = None,
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {"threadId": session_id, "excludeTurns": True}
        if last_turn_id:
            params["lastTurnId"] = last_turn_id
        if name:
            params["name"] = name
        try:
            proc = await self._ensure_proc()
            result = await proc.call("thread/fork", params, timeout=30)
        except TimeoutError:
            return None
        except JsonRpcError as err:
            if err.code == -32601:
                return None
            raise

        if not isinstance(result, dict):
            return None
        thread = result.get("thread")
        if not isinstance(thread, dict):
            thread = {}
        new_id = thread.get("id") or result.get("threadId") or result.get("id")
        if not new_id:
            return None
        return {
            "sessionId": new_id,
            "provider": self.provider,
            "sourceSessionId": session_id,
            "title": name or thread.get("name") or new_id,
            "cwd": thread.get("cwd"),
        }

    async def _resume_thread(
        self, proc: StdioJsonRpcProcess, session_id: str, cwd: Path | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": session_id, "excludeTurns": True, "approvalPolicy": "on-request",
        }
        if cwd is not None:
            params["cwd"] = str(cwd)
        else:
            # Auto-resume must respect the working directory of the persisted session.
            thread = await self._thread_metadata(proc, session_id)
            params["cwd"] = str(ensure_allowed_path(thread["cwd"], self.allowed_roots))
        return await proc.call("thread/resume", params)

    async def _thread_metadata(self, proc: StdioJsonRpcProcess, session_id: str) -> dict[str, Any]:
        result = await proc.call("thread/read", {"threadId": session_id, "includeTurns": False})
        thread = (result or {}).get("thread") or {}
        if thread.get("id") != session_id or not thread.get("cwd"):
            raise RuntimeError("Codex 无法读取原会话信息")
        return thread

    async def _list_history_turns(
        self, proc: StdioJsonRpcProcess, session_id: str, limit: int,
    ) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        params: dict[str, Any] = {"threadId": session_id, "sortDirection": "desc", "itemsView": "full"}
        seen_cursors: set[str] = set()
        while len(turns) < limit:
            result = await proc.call("thread/turns/list", {**params, "limit": min(50, limit - len(turns))})
            turns.extend(result.get("data") or [])
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            params["cursor"] = cursor
        return list(reversed(turns[:limit]))

    async def get_history(self, *, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        proc = await self._ensure_proc()
        limit = min(1000, max(1, limit))
        try:
            turns = await self._list_history_turns(proc, session_id, limit)
        except JsonRpcError as err:
            if err.code == -32600 and "is not materialized yet" in err.message:
                return []
            if err.code != -32601:
                raise
            try:
                res = await proc.call("thread/read", {"threadId": session_id, "includeTurns": True})
                turns = ((res or {}).get("thread") or {}).get("turns") or []
            except JsonRpcError as legacy_err:
                if legacy_err.code == -32600 and "is not materialized yet" in legacy_err.message:
                    return []
                if legacy_err.code != -32601 and "Full-history hydration is deprecated" not in legacy_err.message:
                    raise
                thread = await self._thread_metadata(proc, session_id)
                ensure_allowed_path(thread["cwd"], self.allowed_roots)
                rollout = thread.get("path")
                if not rollout:
                    raise legacy_err
                codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
                path = ensure_allowed_path(rollout, (codex_home / "sessions", codex_home / "archived_sessions"))
                if path.suffix != ".jsonl" or not path.name.endswith(f"-{session_id}.jsonl"):
                    raise legacy_err
                return await asyncio.to_thread(_read_rollout_messages, path, session_id, limit)
        messages: list[dict[str, Any]] = []
        for turn in turns[-limit:]:
            pending_thought: list[str] = []
            pending_tools: list[dict[str, Any]] = []
            pending_text: list[str] = []

            def _flush_assistant() -> None:
                if not pending_thought and not pending_tools and not pending_text:
                    return
                entry: dict[str, Any] = {"role": "assistant", "text": "".join(pending_text)}
                if pending_thought:
                    entry["thought"] = "\n".join(pending_thought)
                if pending_tools:
                    entry["toolCalls"] = list(pending_tools)
                messages.append(entry)
                pending_thought.clear()
                pending_tools.clear()
                pending_text.clear()

            for item in turn.get("items") or []:
                itype = item.get("type")
                if itype == "userMessage":
                    _flush_assistant()
                    text = "".join(p.get("text", "") for p in item.get("content") or [] if isinstance(p, dict))
                    messages.append({"role": "user", "text": text})
                elif itype in ("reasoning", "reasoningSummary"):
                    summary = item.get("summary")
                    chunk = (
                        "\n".join(str(s) for s in summary if s)
                        if isinstance(summary, list)
                        else str(item.get("text") or summary or "")
                    )
                    if chunk:
                        pending_thought.append(chunk)
                elif itype in ("commandExecution", "fileChange", "mcpToolCall"):
                    st_raw = str(item.get("status") or "").lower()
                    st = (
                        "error"
                        if st_raw in ("failed", "error", "declined")
                        else "running"
                        if st_raw in ("inprogress", "in_progress", "running")
                        else "completed"
                    )
                    pending_tools.append(
                        {
                            "callId": str(item.get("id") or uuid4().hex[:8]),
                            "name": str(item.get("tool") or itype),
                            "title": str(item.get("command") or item.get("tool") or item.get("server") or itype),
                            "status": st,
                            "input": item.get("command") or item.get("arguments") or item.get("changes"),
                            "output": str(item.get("aggregatedOutput") or item.get("output") or ""),
                            "error": str(item["error"]) if item.get("error") else None,
                        }
                    )
                elif itype == "agentMessage":
                    pending_text.append(str(item.get("text") or ""))
                elif _is_context_compaction(item) and item.get("id"):
                    _flush_assistant()
                    completed = turn.get("completedAt") or turn.get("startedAt")
                    messages.append(compaction_record(str(item["id"]), at=int(completed * 1000) if isinstance(completed, (int, float)) else 0))
            _flush_assistant()
        return messages[-limit:]

    async def send_prompt(
        self,
        *,
        session_id: str,
        text: str,
        request_id: str,
        emit: EventEmitter,
        request_approval: ApprovalCallback,
        attachments: list[dict[str, Any]] | None = None,
        options: dict[str, str] | None = None,
    ) -> None:
        started = time.monotonic()
        self.metrics.inc("prompts")
        turn = None
        transport_closed = None
        try:
            proc = await self._ensure_proc()
            options = options or {}
            overrides: dict[str, Any] = {k: options[k] for k in ("model", "effort") if options.get(k)}
            if options.get("readOnly"):
                overrides.update(sandboxPolicy={"type": "readOnly"}, approvalPolicy="never")
            orch_cwd = options.get("_orchWorktreeCwd")
            if orch_cwd is not None:
                checkout = ensure_allowed_path(orch_cwd, self.allowed_roots)
                if not checkout.is_dir() or str(checkout) != orch_cwd:
                    raise RuntimeError("Isolated checkout is no longer available")
                overrides["cwd"] = str(checkout)
            if session_id in self._turns:
                raise ValueError("当前会话已有任务运行中")
            turn = ActiveTurn(request_id, "", emit, request_approval, asyncio.get_running_loop().create_future())
            self._turns[session_id] = turn
            transport_closed = asyncio.create_task(proc.wait_closed())
            image_inputs: list[dict[str, Any]] = []
            extra_attachments: list[dict[str, Any]] = []
            for att in attachments or []:
                lp = att.get("localPath") if isinstance(att, dict) else None
                mime = str(att.get("mime") or "") if isinstance(att, dict) else ""
                if lp and mime.startswith("image/"):
                    image_inputs.append({"type": "localImage", "path": str(lp)})
                else:
                    extra_attachments.append(att)
            prompt_text = merge_prompt_with_attachments(text, extra_attachments)
            input_items: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}, *image_inputs]

            async def start_turn() -> dict[str, Any]:
                settings = {**self._defaults.get(session_id, {}), **overrides}
                turn.model = str(settings.get("model") or "")
                return await proc.call("turn/start", {
                    **settings, "threadId": session_id, "input": input_items,
                })

            try:
                turn_res = await start_turn()
            except JsonRpcError as err:
                # Retry only after Codex rejected the first request before starting a turn.
                if err.code != -32600 or not err.message.lower().startswith(("thread not found", "thread not loaded")):
                    raise
                resumed = await self._resume_thread(proc, session_id, checkout) if orch_cwd is not None else (
                    await self._resume_thread(proc, session_id)
                )
                if orch_cwd is not None:
                    self._check_orch_thread(resumed, checkout, session_id)
                self._defaults[session_id] = _turn_defaults(resumed)
                turn_res = await start_turn()
            turn.run_id = str(((turn_res or {}).get("turn") or {}).get("id") or "")
            if not turn.run_id:
                raise RuntimeError("Codex did not return a turn ID")
            await emit({"type": "Accepted", "sessionId": session_id, "runId": turn.run_id, "requestId": request_id, "provider": self.provider})
            while turn.early:
                method, params = turn.early.popleft()
                await self._dispatch_notification(session_id, turn, method, params)
            turn.ready = True
            await asyncio.wait((turn.done, transport_closed), return_when=asyncio.FIRST_COMPLETED)
            if not turn.done.done():
                raise RuntimeError("Codex app-server 连接在本轮完成前关闭")
            await turn.done
        finally:
            self.metrics.observe("prompt_duration_ms", (time.monotonic() - started) * 1000)
            if turn is not None and transport_closed is not None:
                self._turns.pop(session_id, None)
                turn.cancel_approvals()
                transport_closed.cancel()
                turn.done.cancel()
                await asyncio.gather(transport_closed, return_exceptions=True)

    async def steer(self, *, session_id: str, text: str) -> bool:
        turn = self._turns.get(session_id)
        if not turn or turn.done.done() or not turn.run_id:
            return False
        proc = await self._ensure_proc()
        await proc.call("turn/steer", {
            "threadId": session_id,
            "expectedTurnId": turn.run_id,
            "input": [{"type": "text", "text": text}],
        })
        return True

    async def cancel(self, *, session_id: str, run_id: str | None = None) -> None:
        for key in list(self._settled_turns):
            if key[0] == session_id:
                del self._settled_turns[key]
        active = self._turns.get(session_id)
        if active is not None and (not run_id or not active.run_id or active.run_id == run_id):
            active.retain_late_events = False
        if self._proc is None:
            return
        await self._proc.call("turn/interrupt", {"threadId": session_id, **({"turnId": run_id} if run_id else {})})

    def _expire_settled_turns(self, now: float) -> None:
        # Insertions and late frames both move the turn to the end, oldest activity first.
        while self._settled_turns:
            oldest = next(iter(self._settled_turns.values()))
            if now - oldest.last_frame_at < SETTLED_TURN_TTL_SECONDS:
                break
            self._settled_turns.popitem(last=False)

    def _remember_settled_turn(self, thread_id: str, active: ActiveTurn) -> None:
        now = time.monotonic()
        self._expire_settled_turns(now)
        key = (thread_id, active.run_id)
        self._settled_turns[key] = SettledTurn(
            run_id=active.run_id,
            request_id=active.request_id,
            emit=active.emit,
            completed_at=now,
            last_frame_at=now,
            model=active.model,
            usage_seen=active.usage_seen,
            tools=active.tools,
            reasoning_summary_ids=active.reasoning_summary_ids,
            reasoning_text_ids=active.reasoning_text_ids,
        )
        self._settled_turns.move_to_end(key)
        if len(self._settled_turns) > SETTLED_TURN_LIMIT:
            self._settled_turns.popitem(last=False)

    async def rename_session(self, *, session_id: str, title: str) -> dict[str, Any]:
        try:
            proc = await self._ensure_proc()
            await proc.call("thread/name/set", {"threadId": session_id, "name": title})
        except Exception:
            pass
        return {"sessionId": session_id, "title": title}

    async def delete_session(self, *, session_id: str) -> None:
        try:
            proc = await self._ensure_proc()
            await proc.call("thread/archive", {"threadId": session_id})
        except Exception:
            pass

    async def compact_session(self, *, session_id: str) -> dict[str, Any]:
        if session_id in self._compactions:
            return {"supported": True, "message": "Codex 正在压缩上下文"}
        completion = asyncio.get_running_loop().create_future()
        self._compactions[session_id] = completion
        try:
            proc = await self._ensure_proc()
            await self._resume_thread(proc, session_id)
            await proc.call("thread/compact/start", {"threadId": session_id})
            return await asyncio.wait_for(completion, timeout=90)
        except TimeoutError:
            return {"supported": True, "message": "已提交 Codex 压缩请求，等待代理报告结果"}
        except JsonRpcError as err:
            if err.code == -32601:
                return {"supported": False}
            raise
        finally:
            self._compactions.pop(session_id, None)

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "account/updated":
            self._quota_cache = None
            return
        thread_id = str(params.get("threadId") or "")
        if method == "serverRequest/resolved":
            request_id = params.get("requestId")
            logger.debug("Codex resolved server request %r for thread %s", request_id, thread_id)
            if isinstance(request_id, (int, str)):
                active = self._turns.get(thread_id)
                task = active.approvals.pop(request_id, None) if active else None
                if task is not None:
                    task.cancel()
                elif self._proc is not None:
                    # The notification can arrive before the request handler has started.
                    self._proc.cancel_server_request(request_id)
            return
        if method == "thread/status/changed":
            logger.debug("Codex thread %s status changed to %s", thread_id, params.get("status"))
            return
        if method == "turn/started":
            # send_prompt owns the turn and emits Accepted after its run ID is known.
            return
        if method == "error":
            error = params.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else error
            logger.warning("Codex error for thread %s (willRetry=%s): %s", thread_id, params.get("willRetry"), message)
        completion = self._compactions.get(thread_id)
        if completion and not completion.done() and method == "turn/completed":
            turn_data = params.get("turn") or {}
            if turn_data.get("status") in ("failed", "interrupted"):
                completion.set_result({"supported": True, "message": "Codex 未完成上下文压缩"})
        await self._dispatch_notification(thread_id, self._turns.get(thread_id), method, params, buffer_early=True)

    async def _complete_compaction(
        self, thread_id: str, active: ActiveTurn | None, item_id: str, params: dict[str, Any], buffer_early: bool,
    ) -> None:
        if item_id in self._seen_compactions:
            return
        frame = compaction_frame(compaction_record(item_id))
        completion = self._compactions.get(thread_id)
        if completion is not None and not completion.done():
            self._seen_compactions.add(item_id)
            completion.set_result(frame)
        elif active is not None and not active.done.done():
            if buffer_early and not active.ready:
                active.early.append(("item/completed", params))
                return
            self._seen_compactions.add(item_id)
            await active.emit({**frame, "sessionId": thread_id, "runId": active.run_id, "requestId": active.request_id})
        elif self.on_external_compaction is not None:
            run_id = params.get("turnId") or params.get("turn_id")
            self._seen_compactions.add(item_id)
            await self.on_external_compaction({
                **frame, "provider": self.provider, "sessionId": thread_id,
                **({"runId": str(run_id)} if run_id else {}),
            })

    async def _dispatch_notification(
        self, thread_id: str, active: ActiveTurn | None, method: str, params: dict[str, Any], *,
        buffer_early: bool = False,
    ) -> None:
        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and _is_context_compaction(item):
                if thread_id and item.get("id"):
                    await self._complete_compaction(thread_id, active, str(item["id"]), params, buffer_early)
                return
        notified_turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        event_turn_id = params.get("turnId") or params.get("turn_id") or notified_turn.get("id")
        if method == "thread/tokenUsage/updated" and not event_turn_id:
            usage = params.get("tokenUsage") or params.get("token_usage")
            if isinstance(usage, dict):
                event_turn_id = usage.get("turnId")
        event_turn_id = str(event_turn_id or "")
        now = time.monotonic()
        self._expire_settled_turns(now)
        key = (thread_id, event_turn_id)
        settled = self._settled_turns.get(key) if event_turn_id else None
        matches_active = active is not None and (not event_turn_id or event_turn_id == active.run_id)
        if buffer_early and active is not None and not active.ready and (matches_active or settled is None):
            # Pending turn notifications wait for Accepted. A known older turn can emit now.
            active.early.append((method, params))
            return

        self.metrics.inc("notifications")
        if active is not None and matches_active and not active.done.done():
            turn: ActiveTurn | SettledTurn = active
        elif settled is not None:
            settled.last_frame_at = now
            self._settled_turns.move_to_end(key)
            turn = settled
        else:
            return

        run_id = turn.run_id
        request_id = turn.request_id

        async def emit(event: dict[str, Any]) -> None:
            await turn.emit({**event, "sessionId": thread_id, "runId": run_id, "requestId": request_id})

        if method == "error" and isinstance(turn, ActiveTurn):
            error = params.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else error
            if message:
                turn.last_error = str(message)
        elif method == "item/agentMessage/delta":
            await emit({"type": "TextDelta", "sessionId": thread_id, "text": str(params.get("delta") or "")})
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            item_id = params.get("itemId") or params.get("contentIndex", "")
            item_key = str(item_id) if item_id is not None else ""
            if method == "item/reasoning/summaryTextDelta":
                if item_key in turn.reasoning_text_ids:
                    return
                turn.reasoning_summary_ids.add(item_key)
            else:
                if item_key in turn.reasoning_summary_ids:
                    return
                turn.reasoning_text_ids.add(item_key)
            await emit({"type": "ThoughtDelta", "text": str(params.get("delta") or "")})
        elif method == "item/started":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            if itype in ("commandExecution", "fileChange", "mcpToolCall"):
                call_id = str(item.get("id") or uuid4().hex[:8])
                name = str(item.get("tool") or itype)
                title = str(item.get("command") or item.get("tool") or item.get("server") or itype)
                turn.tools[call_id] = {"name": name, "title": title, "started": time.monotonic()}
                tool_input = item.get("command") or item.get("arguments") or item.get("changes")
                await emit(
                    build_tool_call_update(
                        session_id=thread_id,
                        call_id=call_id,
                        name=name,
                        status="running",
                        run_id=run_id,
                        request_id=request_id,
                        title=title,
                        tool_input=tool_input,
                    )
                )
        elif method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/outputDelta"):
            call_id = str(params.get("itemId") or params.get("callId") or "")
            delta = str(params.get("delta") or "")
            if call_id and delta:
                tmeta = turn.tools.get(call_id, {})
                await emit(
                    build_tool_call_update(
                        session_id=thread_id,
                        call_id=call_id,
                        name=str(tmeta.get("name") or "tool"),
                        status="running",
                        run_id=run_id,
                        request_id=request_id,
                        title=tmeta.get("title"),
                        delta_output=delta,
                    )
                )
        elif method == "item/mcpToolCall/progress":
            call_id = str(params.get("itemId") or "")
            message = str(params.get("message") or "")
            if call_id and message:
                tmeta = turn.tools.get(call_id, {})
                await emit(
                    build_tool_call_update(
                        session_id=thread_id,
                        call_id=call_id,
                        name=tmeta.get("name") or "mcpToolCall",
                        status="running",
                        title=tmeta.get("title") or "mcpToolCall",
                        delta_output=message,
                    )
                )
        elif method == "item/completed":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            if itype in ("commandExecution", "fileChange", "mcpToolCall"):
                call_id = str(item.get("id") or uuid4().hex[:8])
                tmeta = turn.tools.pop(call_id, {})
                started = tmeta.get("started")
                duration_ms = int((time.monotonic() - started) * 1000) if isinstance(started, (int, float)) else None
                raw_status = str(item.get("status") or "").lower()
                failed = raw_status in ("failed", "error", "declined") or (
                    item.get("exitCode") not in (None, 0)
                )
                name = str(item.get("tool") or tmeta.get("name") or itype)
                title = str(item.get("command") or tmeta.get("title") or name)
                out_text = item.get("aggregatedOutput") or item.get("output")
                err_text = str(item["error"]) if item.get("error") else ("Execution failed" if failed and not out_text else None)
                await emit(
                    build_tool_call_update(
                        session_id=thread_id,
                        call_id=call_id,
                        name=name,
                        status="error" if failed else "completed",
                        run_id=run_id,
                        request_id=request_id,
                        title=title,
                        tool_input=item.get("command") or item.get("arguments") or item.get("changes"),
                        output=str(out_text) if out_text is not None else None,
                        error=err_text,
                        duration_ms=duration_ms,
                    )
                )
        elif method == "item/plan/delta":
            # turn/plan/updated carries the full snapshot. Experimental deltas can assemble an incorrect plan.
            logger.debug("Codex plan delta itemId=%r length=%d", params.get("itemId"), len(str(params.get("delta") or "")))
        elif method == "turn/plan/updated":
            raw_plan = params.get("plan") or params.get("steps") or []
            if isinstance(raw_plan, list):
                items = [
                    {
                        "id": str(s.get("id") or idx),
                        "content": str(s.get("step") or s.get("content") or s.get("title") or ""),
                        "status": _map_plan_status(s.get("status")),
                    }
                    for idx, s in enumerate(raw_plan)
                    if isinstance(s, dict) and str(s.get("step") or s.get("content") or s.get("title") or "").strip()
                ]
                await emit(build_todo_updated_event(session_id=thread_id, items=items, run_id=run_id, request_id=request_id))
        elif method == "item/fileChange/patchUpdated":
            changes = params.get("changes") or []
            if changes:
                parsed = _diff_snapshot_from_patch(changes)
                await emit({"type": "DiffSnapshot", "perTurn": True, **parsed})
        elif method == "turn/diff/updated":
            diff_text = str(params.get("diff") or "")
            if diff_text.strip():
                parsed = _parse_unified_diff_text(diff_text)
                await emit(
                    {
                        "type": "DiffSnapshot",
                        "sessionId": thread_id,
                        **({"runId": run_id} if run_id else {}),
                        "perTurn": True,
                        **parsed,
                    }
                )
        elif method == "thread/tokenUsage/updated":
            usage_root = params.get("tokenUsage") or params.get("token_usage") or {}
            if not isinstance(usage_root, dict):
                return
            if usage_root.get("turnId") and str(usage_root["turnId"]) != run_id:
                return
            total_raw = usage_root.get("total") or usage_root.get("total_token_usage") or usage_root
            last_raw = usage_root.get("last") or usage_root.get("last_token_usage") or {}
            total_c = extract_usage_counts(total_raw if isinstance(total_raw, dict) else {})
            last_c = extract_usage_counts(last_raw) if isinstance(last_raw, dict) and last_raw else {}
            ctx_win = safe_token_int(usage_root.get("modelContextWindow") or usage_root.get("model_context_window")) or None
            if sum(total_c.values()) > 0 or sum(last_c.values()) > 0:
                turn.usage_seen = True
                await emit(
                    build_token_usage_event(
                        session_id=thread_id,
                        run_id=run_id,
                        request_id=request_id,
                        scope="cumulative",
                        input_tokens=total_c["inputTokens"],
                        cached_input_tokens=total_c["cachedInputTokens"],
                        output_tokens=total_c["outputTokens"],
                        reasoning_tokens=total_c["reasoningTokens"],
                        total_tokens=total_c["totalTokens"],
                        last_input_tokens=last_c["inputTokens"] if last_c else None,
                        last_cached_input_tokens=last_c["cachedInputTokens"] if last_c else None,
                        last_output_tokens=last_c["outputTokens"] if last_c else None,
                        last_reasoning_tokens=last_c["reasoningTokens"] if last_c else None,
                        last_total_tokens=last_c["totalTokens"] if last_c else None,
                        context_window=ctx_win,
                        model=turn.model or None,
                        source="exact",
                    )
                )
        elif method == "turn/completed" and isinstance(turn, ActiveTurn):
            turn.cancel_approvals()
            usage_raw = notified_turn.get("usage") or params.get("usage")
            if isinstance(usage_raw, dict) and not turn.usage_seen:
                c = extract_usage_counts(usage_raw)
                ctx_win = safe_token_int(usage_raw.get("modelContextWindow") or params.get("modelContextWindow")) or None
                if sum(c.values()) > 0:
                    await emit(
                        build_token_usage_event(
                            session_id=thread_id,
                            run_id=run_id,
                            request_id=request_id,
                            scope="turn",
                            input_tokens=c["inputTokens"],
                            cached_input_tokens=c["cachedInputTokens"],
                            output_tokens=c["outputTokens"],
                            reasoning_tokens=c["reasoningTokens"],
                            total_tokens=c["totalTokens"],
                            context_window=ctx_win,
                            model=turn.model or None,
                            source="exact",
                        )
                    )
            status = str(notified_turn.get("status") or "completed")
            if status == "failed":
                error = notified_turn.get("error")
                message = error.get("message") if isinstance(error, dict) else error
                await emit({"type": "Failed", "code": "codex_turn_failed", "message": turn.last_error or str(message or "Codex 执行失败")})
            elif status == "interrupted":
                await emit({"type": "Failed", "code": "cancelled", "message": "已中断当前 Codex 任务"})
            else:
                await emit({"type": "Completed"})
            if not turn.done.done():
                if turn.retain_late_events:
                    self._remember_settled_turn(thread_id, turn)
                turn.done.set_result(None)

    async def _on_server_request(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.metrics.inc("server_requests")
        decision = "deny"
        if method in APPROVAL_METHODS:
            self.metrics.inc("approvals")
            sid = str(params.get("threadId") or params.get("conversationId") or "")
            active = self._turns.get(sid)
            turn_id = params.get("turnId")
            if active and not active.done.done() and (not turn_id or not active.run_id or turn_id == active.run_id):
                call_id = str(params.get("itemId") or params.get("callId") or uuid4().hex)
                cmd = str(params.get("command") or params.get("reason") or method)
                request_id = server_request_id.get()
                task = asyncio.current_task()
                if request_id is not None and task is not None:
                    active.approvals[request_id] = task
                try:
                    decision = await active.approve(sid, call_id, cmd, "high")
                finally:
                    if request_id is not None and active.approvals.get(request_id) is task:
                        active.approvals.pop(request_id, None)
        elif method in (USER_INPUT, MCP_ELICITATION):
            logger.warning("Codex server request %s has no answer channel", method)

        try:
            return build_response(method, params, decision)
        except UnsupportedServerRequest as exc:
            logger.warning("%s (blocking=%s)", exc.message, exc.blocking)
            if exc.blocking:
                raise
            return None
