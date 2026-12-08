"""OpenCode 适配器：对接 `opencode serve` REST + SSE `/event` 接口。"""

import asyncio
from contextlib import AsyncExitStack
from collections import Counter
from datetime import datetime
from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ..config import PathOutsideAllowedRootsError, ensure_allowed_path
from ..metrics import MetricsRegistry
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
    safe_token_int,
)

_QUIET_TURN_SECONDS = 120.0
_V2_RECEIPT_SECONDS = 12.0
_V2_RECEIPT_PAGE = 100
_SERVE_READY_TIMEOUT_SECONDS = 15.0
_SERVE_READY_POLL_SECONDS = 0.5
_V2_COMPACTION_ENDED = {
    "session.next.compaction.ended", "session.next.compaction.ended.1", "session.compaction.ended", "session.compacted",
}
logger = logging.getLogger(__name__)


class UnsupportedProtocol(RuntimeError):
    pass


class OpenCodeOrchModelUnavailable(UnsupportedProtocol):
    code = "opencode_model_unavailable"


class _SessionNotFound(PathOutsideAllowedRootsError):
    pass


def _permission_description(data: dict[str, Any], prefix: str | None = None) -> str:
    v2 = prefix == "/api" or (prefix is None and "permission" not in data)
    action_key, targets_key = ("action", "resources") if v2 else ("permission", "patterns")
    action = data.get(action_key) or data.get("title") or data.get("resource") or data.get("type") or "tool"
    resources = data.get(targets_key) or []
    if isinstance(resources, str):
        resources = [resources]
    targets = ", ".join(str(resource) for resource in resources)
    return f"{action}: {targets}" if targets else str(action)


def _permission_reply_path(prefix: str, session_id: str, perm_id: str) -> str:
    if prefix == "/api":
        return f"/api/session/{session_id}/permission/{perm_id}/reply"
    return f"/permission/{perm_id}/reply"


def _question_fields(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "key": str(index),
            "title": question.get("header") or question.get("question"),
            "description": question.get("question"),
            "type": "multiselect" if question.get("multiple") else "string",
            "custom": question.get("custom", True),
            "required": True,
            "options": [{**option, "value": option["label"]} for option in question.get("options", [])],
        }
        for index, question in enumerate(questions)
    ]


def _question_answers(answer: dict[str, Any]) -> list[list[str]]:
    supplied = answer.get("answers")
    indexed_keys = [str(index) for index in range(len(answer))]
    if isinstance(supplied, list) and all(isinstance(values, list) for values in supplied):
        values_by_question = supplied
    elif answer.keys() == set(indexed_keys):
        values_by_question = [answer[key] for key in indexed_keys]
    else:
        values_by_question = list(answer.values())
    return [[value for value in (values if isinstance(values, list) else [values]) if isinstance(value, str) and value]
            for values in values_by_question]


def _opencode_compaction(message: dict[str, Any], *, event_id: str | None = None) -> dict[str, Any] | None:
    info = message.get("info")
    if isinstance(info, dict):
        if info.get("role") != "assistant" or info.get("summary") is not True or info.get("error"):
            return None
        summary = "".join(str(part.get("text") or "") for part in message.get("parts") or []
                          if isinstance(part, dict) and part.get("type") == "text")
    elif message.get("type") == "compaction" and message.get("status", "completed") == "completed":
        info = message
        summary = str(message.get("summary") or "")
    else:
        return None
    boundary_id = info.get("id") or message.get("id") or event_id
    if not boundary_id:
        return None
    timestamp = info.get("time")
    at = (timestamp.get("completed") or timestamp.get("created")) if isinstance(timestamp, dict) else None
    return compaction_record(str(boundary_id), summary=summary if summary.strip() else "",
                             at=int(at) if isinstance(at, (int, float)) else 0)


def _extract_incremental_text(
    cache: dict[str, str],
    part_id: str,
    delta: Any,
    full_text: Any,
) -> str:
    """兼容增量 delta 与全量 text，只提取尚未下发的片段。"""
    prev = cache.get(part_id, "")
    full = str(full_text or "")
    if full and (full == prev or prev.startswith(full)):
        return ""
    if full and prev and full.startswith(prev):
        cache[part_id] = full
        return full[len(prev):]
    if isinstance(delta, str) and delta:
        cache[part_id] = full or (prev + delta)
        return delta
    if not full:
        return ""
    cache[part_id] = full
    return full


def _extract_content_media(content: Any, tool_input: Any = None) -> list[dict[str, Any]]:
    """从 OpenCode content 数组中提取图片或文件媒体块（例如 read 工具返回的 data:image/... URI）。"""
    if not isinstance(content, list):
        return []
    fallback_path = ""
    if isinstance(tool_input, dict):
        for k in ("path", "filePath", "file", "target_file", "filename"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                fallback_path = v.strip()
                break
    media: list[dict[str, Any]] = []
    for idx, c in enumerate(content):
        if not isinstance(c, dict):
            continue
        ctype = str(c.get("type") or "").lower()
        uri = str(c.get("uri") or c.get("url") or "").strip()
        if not uri and isinstance(c.get("data"), str) and c.get("data"):
            raw_mime = str(c.get("mime") or "application/octet-stream")
            uri = f"data:{raw_mime};base64,{c['data']}"
        if not uri:
            continue
        if ctype not in ("file", "image") and not uri.startswith("data:"):
            continue
        mime = str(c.get("mime") or "").strip()
        if not mime and uri.startswith("data:") and ";" in uri:
            mime = uri[5:].split(";", 1)[0].strip()
        if not mime:
            mime = "image/png" if (ctype == "image" or uri.startswith("data:image/")) else "application/octet-stream"
        raw_name = str(c.get("filename") or c.get("name") or "").strip()
        if not raw_name and fallback_path:
            raw_name = Path(fallback_path.replace("\\", "/")).name
        if not raw_name:
            ext = mime.split("/")[-1].split("+")[0] if "/" in mime else "bin"
            if ext == "jpeg":
                ext = "jpg"
            raw_name = f"media-{idx + 1}.{ext}"
        item: dict[str, Any] = {
            "id": str(c.get("id") or f"media-{idx + 1}-{uuid4().hex[:6]}"),
            "url": uri,
            "fileName": raw_name,
            "mime": mime,
        }
        if fallback_path:
            item["filePath"] = fallback_path
        media.append(item)
    return media


def _extract_opencode_tool_payload(part: dict[str, Any]) -> dict[str, Any]:
    """解析 OpenCode tool part（兼容 v1/v2 state、内容块、入参、输出、媒体与耗时）。"""
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    raw_status = str(state.get("status") or "running").lower()
    status = "completed" if raw_status == "completed" else "error" if raw_status in ("error", "failed") else "running"
    tm = state.get("time") if isinstance(state.get("time"), dict) else (part.get("time") if isinstance(part.get("time"), dict) else {})
    duration_ms: int | None = None
    start_ms = tm.get("start") if isinstance(tm.get("start"), (int, float)) else (tm.get("ran") if isinstance(tm.get("ran"), (int, float)) else tm.get("created"))
    end_ms = tm.get("end") if isinstance(tm.get("end"), (int, float)) else tm.get("completed")
    if isinstance(start_ms, (int, float)) and isinstance(end_ms, (int, float)):
        duration_ms = max(0, int(end_ms - start_ms))
    out_val = state.get("output")
    if out_val is None and isinstance(state.get("content"), list):
        chunks = [str(c.get("text") or "") for c in state["content"] if isinstance(c, dict) and c.get("type") == "text"]
        if chunks:
            out_val = "\n".join(chunks)
    err_val = state.get("error")
    tool_input = state.get("input")
    media = _extract_content_media(state.get("content"), tool_input)
    name = str(part.get("tool") or part.get("name") or "tool")
    title = str(state.get("title") or "") or _summarize_tool_title(name, tool_input)
    res: dict[str, Any] = {
        "callId": str(part.get("callID") or part.get("id") or uuid4().hex),
        "name": name,
        "status": status,
        "title": title,
        "input": tool_input,
        "output": str(out_val) if out_val is not None else None,
        "error": str(err_val) if err_val is not None else None,
        "durationMs": duration_ms,
    }
    if media:
        res["media"] = media
    return res


def _summarize_tool_title(name: str, tool_input: Any) -> str | None:
    if isinstance(tool_input, dict):
        for key in ("command", "path", "filePath", "pattern", "query", "url", "description"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:120]
    elif isinstance(tool_input, str) and tool_input.strip():
        return tool_input.strip()[:120]
    return name or None


def _extract_v2_tool_output(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("text")]
        if chunks:
            return "\n".join(chunks)
    return None


def _failure_from_error(error: Any) -> tuple[str, str]:
    """把 opencode 的 error 结构压成 (message, code)，供 Failed 事件使用。"""
    if isinstance(error, dict):
        raw = error.get("data")
        data: dict[str, Any] = raw if isinstance(raw, dict) else {}
        message = str(data.get("message") or error.get("message") or error.get("name") or "").strip()
        code = str(data.get("statusCode") or error.get("name") or "")
        return message or "opencode 运行失败", code
    return (str(error).strip() or "opencode 运行失败"), ""


def _go_quota_windows(meters: object, *, console: bool) -> list[dict[str, Any]]:
    if not isinstance(meters, dict):
        return []
    windows = []
    for key, kind, minutes in (("rolling", "primary", 300), ("weekly", "secondary", 10080), ("monthly", "monthly", None)):
        meter = meters.get(key)
        if not isinstance(meter, dict):
            continue
        percent = meter.get("percent")
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            continue
        reset = meter.get("resetsAt")
        resets_at = None
        if console and type(reset) in (int, float) and 1000 <= reset <= 253402300799000:
            resets_at = int(reset / 1000)
        elif not console and isinstance(reset, str):
            try:
                parsed = datetime.fromisoformat(reset)
                timestamp = parsed.timestamp() if parsed.tzinfo is not None else 0
                if 1 <= timestamp <= 253402300799:
                    resets_at = int(timestamp)
            except (ValueError, OverflowError, OSError):
                pass
        limited = meter.get("limited") is True if console else meter.get("status") == "rate-limited"
        windows.append({"group": "OpenCode Go", "kind": kind, "windowMinutes": minutes,
                        "remainingPercent": 0 if limited else 100 - percent, "resetsAt": resets_at})
    return windows


class OpenCodeAdapter(AgentAdapter):
    provider = "opencode"

    def __init__(
        self,
        allowed_roots: tuple[Path, ...],
        *,
        serve_url: str = "http://127.0.0.1:4096",
        username: str | None = None,
        password: str | None = None,
        command: str = "opencode",
        auto_start: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.allowed_roots = allowed_roots
        self.serve_url = serve_url.rstrip("/")
        self.command = command
        self.auto_start = auto_start
        self.metrics = MetricsRegistry()
        eff_pw = password if password is not None else os.environ.get("OPENCODE_SERVER_PASSWORD")
        eff_user = username or os.environ.get("OPENCODE_SERVER_USERNAME") or "opencode"
        self._username = eff_user
        self._password = eff_pw
        self._auth = httpx.BasicAuth(eff_user, eff_pw) if eff_pw is not None else None
        self._transport = transport
        self._generation: Literal["1.x", "2.x"] | None = None
        self._global_forms: dict[str, set[str]] = {}
        self._seen_compactions: dict[str, set[str]] = {}
        self._model_context_windows: dict[str, int] = {}
        self._model_efforts: dict[str, set[str]] = {}
        self._managed_proc: asyncio.subprocess.Process | None = None
        self._managed_lock = asyncio.Lock()
        self._go_api_key = os.environ.get("OPENCODE_GO_API_KEY", "").strip()
        self._quota_lock = asyncio.Lock()
        self._quota_cache: tuple[float, dict[str, Any]] | None = None

    def _client(self) -> httpx.AsyncClient:
        # Local startup checks and normal requests must address the same server.
        # A system proxy can otherwise break discovery or receive local Basic Auth.
        host = urlsplit(self.serve_url).hostname or ""
        try:
            local = ip_address(host).is_loopback
        except ValueError:
            local = host == "localhost"
        options = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(
            auth=self._auth, trust_env=not local,
            timeout=httpx.Timeout(180.0, connect=4.0), **options,
        )

    def _is_local_serve(self) -> bool:
        try:
            endpoint = urlsplit(self.serve_url)
            return bool(
                endpoint.scheme in ("http", "https")
                and not (endpoint.username or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment)
                and ip_address(endpoint.hostname or "").is_loopback
            )
        except ValueError:
            return False

    @property
    def supports_orch_worktree(self) -> bool:
        return self._is_local_serve() and self._generation == "2.x"

    def _isolated_client(self) -> httpx.AsyncClient:
        if not self._is_local_serve():
            raise UnsupportedProtocol("Isolated OpenCode requires a direct loopback serve endpoint")
        options = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(
            auth=self._auth, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(180.0, connect=4.0), **options,
        )

    async def read_auth_status(self) -> dict[str, Any] | None:
        directory = getattr(self, "_default_cwd", None) or (
            self.allowed_roots[0] if self.allowed_roots else None
        )
        params = {"directory": str(directory)} if directory else None
        v2_params = {"location[directory]": str(directory)} if directory else None

        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            for candidate in ("/api", "") if prefix else ("",):
                try:
                    response = await c.get(
                        f"{self.serve_url}{candidate}/provider",
                        params=v2_params if candidate else params, timeout=6,
                    )
                    catalog = self._optional_json(response)
                except httpx.HTTPError:
                    continue
                if not isinstance(catalog, dict):
                    continue
                rows = catalog.get("all", catalog.get("data") if candidate else None)
                if isinstance(rows, list):
                    break
            else:
                return None

            try:
                response = await c.get(
                    f"{self.serve_url}{prefix}/provider/auth",
                    params=v2_params if prefix else params, timeout=6,
                )
                if prefix and response.status_code == 404:
                    response = await c.get(f"{self.serve_url}/provider/auth", params=params, timeout=6)
                methods = self._optional_json(response)
            except httpx.HTTPError:
                methods = None

        connected = catalog.get("connected")
        default = catalog.get("default")
        auth_methods = {}
        if isinstance(methods, dict):
            for provider_id, entries in methods.items():
                if isinstance(entries, list):
                    auth_methods[provider_id] = [
                        {key: method[key] for key in ("type", "label", "name") if isinstance(method.get(key), str)}
                        for method in entries if isinstance(method, dict)
                    ]
        return {
            "providers": [row["id"] for row in rows if isinstance(row, dict)
                          and isinstance(row.get("id"), str) and row["id"]],
            "connected": [item for item in connected if isinstance(item, str)] if isinstance(connected, list) else [],
            "default": {key: model for key, model in default.items() if isinstance(model, str)}
            if isinstance(default, dict) else {},
            "authMethods": auth_methods,
        }

    def service_status(self) -> dict[str, Any]:
        proc = self._managed_proc
        running = proc is not None and proc.returncode is None
        url = urlsplit(self.serve_url)
        return {
            "serveUrl": url._replace(netloc=url.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl(),
            "autoStart": bool(self.auto_start),
            "managed": proc is not None,
            "running": running,
            "pid": proc.pid if running else None,
        }

    async def read_subscription_quota(self) -> dict[str, Any]:
        async with self._quota_lock:
            if self._quota_cache and time.monotonic() - self._quota_cache[0] < 60:
                return self._quota_cache[1]
            windows = []
            try:
                if self._go_api_key:
                    options = {"transport": self._transport} if self._transport is not None else {}
                    async with httpx.AsyncClient(timeout=6, follow_redirects=False, **options) as client:
                        response = await client.get("https://opencode.ai/zen/go/v1/usage", headers={
                            "Authorization": f"Bearer {self._go_api_key}",
                            "Accept": "application/json",
                            "User-Agent": "Studiolo-Agent-Node",
                        })
                    payload = self._require_json_or_no_content(response)
                    windows = _go_quota_windows(payload.get("usage") if isinstance(payload, dict) else None, console=False)
                else:
                    async with self._client() as client:
                        response = await client.get(f"{self.serve_url}/api/experimental/usage/limits", timeout=6)
                    payload = self._require_json_or_no_content(response)
                    info = payload.get("data") if isinstance(payload, dict) else None
                    windows = _go_quota_windows(info.get("go") if isinstance(info, dict) else None, console=True)
                status = "ready" if windows else "no_data"
            except httpx.HTTPStatusError as exc:
                status = "no_data" if exc.response.status_code in (401, 403) else "unavailable"
                if not self._go_api_key and exc.response.status_code == 404:
                    status = "unsupported"
            except UnsupportedProtocol:
                status = "unsupported"
            except (httpx.HTTPError, ValueError):
                status = "unavailable"
            result = {"status": status, "windows": windows, "checkedAt": int(time.time())}
            self._quota_cache = (time.monotonic(), result)
            return result

    async def _ensure_managed_serve(self) -> None:
        """若开启 auto_start 且本机 loopback serve 未监听，自动拉起托管 `opencode serve` 并注入随机/配置密钥。"""
        if not self.auto_start:
            return
        parsed = urlsplit(self.serve_url)
        if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            return
        async with self._managed_lock:
            if self._managed_proc is not None and self._managed_proc.returncode is None:
                return
            try:
                async with self._client() as c:
                    if await self._probe_api_prefix(c) is not None:
                        return
            except Exception:
                pass
            cmd_path = shutil.which(f"{self.command}.cmd") if os.name == "nt" else None
            resolved = cmd_path or shutil.which(self.command)
            if resolved and resolved.lower().endswith(".ps1"):
                alt_cmd = Path(resolved).with_suffix(".cmd")
                if alt_cmd.is_file():
                    resolved = str(alt_cmd)
            if not resolved:
                return
            if not self._password:
                self._password = secrets.token_urlsafe(18)
                self._auth = httpx.BasicAuth(self._username, self._password)
            port = str(parsed.port or 4096)
            env = os.environ.copy()
            env["OPENCODE_SERVER_PASSWORD"] = self._password
            env["OPENCODE_SERVER_USERNAME"] = self._username
            argv = [resolved, "serve", "--hostname", parsed.hostname or "127.0.0.1", "--port", port]
            self._managed_proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.allowed_roots[0]),
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            for _ in range(25):
                await asyncio.sleep(0.2)
                if self._managed_proc.returncode is not None:
                    break
                try:
                    async with self._client() as c:
                        prefix = await self._probe_api_prefix(c)
                except Exception:
                    continue
                if prefix is not None:
                    await self._wait_serve_ready()
                    return
            await self._wait_serve_ready()

    async def _wait_serve_ready(self) -> None:
        try:
            async with asyncio.timeout(_SERVE_READY_TIMEOUT_SECONDS), self._client() as client:
                while True:
                    try:
                        prefix = await self._probe_api_prefix(client)
                        if prefix is not None:
                            async with client.stream("GET", f"{self.serve_url}{prefix}/provider") as response:
                                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                                if response.status_code == 200 and (
                                    content_type == "application/json" or content_type.endswith("+json")
                                ):
                                    return
                                provider_missing = response.status_code == 404
                            if provider_missing:
                                async with client.stream("GET", f"{self.serve_url}/global/health") as response:
                                    if response.status_code == 200:
                                        return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(_SERVE_READY_POLL_SECONDS)
        except TimeoutError:
            return

    async def close(self) -> None:
        proc = self._managed_proc
        self._managed_proc = None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                proc.kill()

    @staticmethod
    def _is_json_response(res: httpx.Response) -> bool:
        if not res.is_success or res.status_code == 204:
            return False
        ctype = res.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype:
            return ctype == "application/json" or ctype.endswith("+json")
        txt = res.text.lstrip()
        return txt.startswith("{") or txt.startswith("[")

    @classmethod
    def _optional_json(cls, res: httpx.Response) -> Any:
        if res.status_code in (404, 405, 501):
            return None
        res.raise_for_status()
        if not cls._is_json_response(res):
            return None
        try:
            return res.json()
        except ValueError:
            return None

    async def _detect_api_prefix(self, client: httpx.AsyncClient) -> str:
        if self._generation is None:
            self._generation = await self._detect_generation(client)
        return "/api" if self._generation == "2.x" else ""

    @classmethod
    def _require_json_or_no_content(cls, res: httpx.Response) -> Any:
        res.raise_for_status()
        if res.status_code == 204:
            return None
        if cls._is_json_response(res):
            try:
                return res.json()
            except ValueError:
                pass
        raise UnsupportedProtocol(f"Expected a JSON response from OpenCode for {res.request.method} {res.request.url.path}")

    async def _observe_release(self, client: httpx.AsyncClient) -> tuple[Literal["1.x", "2.x"] | None, str]:
        def release(value: Any) -> tuple[Literal["1.x", "2.x"] | None, str]:
            version = value.strip() if isinstance(value, str) else ""
            match = re.match(r"\s*(\d+)(?:\.|$)", str(version or ""))
            if not match:
                return None, version
            generation = "1.x" if match.group(1) == "1" else "2.x" if match.group(1) == "2" else None
            return generation, version

        try:
            info = await client.get(f"{self.serve_url}/api/info", timeout=2)
            if info.status_code == 404:
                return "1.x", ""
            if info.status_code == 200:
                payload = self._optional_json(info)
                if isinstance(payload, dict):
                    observed = release(payload.get("version"))
                    if observed[0]:
                        return observed
        except httpx.HTTPError:
            pass

        for path in ("/global/health", "/api/health"):
            try:
                response = await client.get(f"{self.serve_url}{path}", timeout=2)
                if response.status_code == 200:
                    payload = self._optional_json(response)
                    if isinstance(payload, dict):
                        observed = release(payload.get("version"))
                        if observed[0]:
                            return observed
                        if not observed[1]:
                            return "1.x", ""
            except httpx.HTTPError:
                continue
        return None, ""

    async def _detect_generation(self, client: httpx.AsyncClient) -> Literal["1.x", "2.x"] | None:
        return (await self._observe_release(client))[0]

    @staticmethod
    def _v2_receipt_protocol(version: str) -> bool:
        """Select before any prompt POST; never probe a schema by submitting a turn."""
        if version == "2.4.4":
            return True
        # The integration previously used the nested pre-2.4.4 shape. Don't
        # assume later/unidentified builds are safe to send to by trial/error.
        parts = re.fullmatch(r"2\.([0-9]{1,4})\.([0-9]{1,4})(?:[-+][A-Za-z0-9.\-]+)?", version)
        if parts and (int(parts[1]), int(parts[2])) < (4, 4):
            return False
        raise UnsupportedProtocol("OpenCode v2 的提示协议版本未验证；本次未提交提示")

    async def _probe_api_prefix(self, client: httpx.AsyncClient) -> str | None:
        generation = await self._detect_generation(client)
        if generation is None:
            return None
        return "/api" if generation == "2.x" else ""

    async def probe(self) -> AdapterProbe:
        caps = (
            "chat",
            "history",
            "approval",
            "worktree",
            "models",
            "files",
            "diff",
            "checkpoints",
            "todos",
            "agents",
            "mcp",
            "forms",
            "subagents",
            "context-usage",
            "context-compact",
        )
        key_quota_caps = (*caps, "subscription-quota") if self._go_api_key else caps
        try:
            await self._ensure_managed_serve()
            client = self._isolated_client if self._is_local_serve() else self._client
            async with client() as c:
                generation = await self._detect_generation(c)
                self._generation = generation
                if generation is not None:
                    capabilities = (*caps, "subscription-quota") if generation == "2.x" else key_quota_caps
                    return AdapterProbe(provider=self.provider, version=f"opencode-{generation}", status="ready", capabilities=capabilities)
        except (httpx.HTTPError, OSError, RuntimeError):
            logger.debug("OpenCode probe failed", exc_info=True)
        return AdapterProbe(provider=self.provider, version="", status="unavailable", capabilities=key_quota_caps)

    async def list_models(self) -> list[dict[str, Any]]:
        models: dict[str, dict[str, Any]] = {}

        def add(provider: str, model_id: str, row: dict[str, Any]) -> None:
            if not model_id:
                return
            full_id = f"{provider}/{model_id}" if provider else model_id
            variants = row.get("variants") or []
            if isinstance(variants, dict):
                efforts = list(variants)
            elif isinstance(variants, list):
                efforts = [str(v["id"]) if isinstance(v, dict) else v for v in variants
                           if isinstance(v, str) or (isinstance(v, dict) and v.get("id"))]
            else:
                efforts = []
            self._model_efforts.setdefault(full_id, set()).update(efforts)
            ctx = (row.get("limit") or {}).get("context")
            if isinstance(ctx, int) and ctx > 0:
                self._model_context_windows[full_id] = ctx
                if not provider:
                    self._model_context_windows[model_id] = ctx
            if full_id in models:
                models[full_id]["efforts"] = list(dict.fromkeys([*models[full_id]["efforts"], *efforts]))
            else:
                models[full_id] = {"id": full_id, "label": str(row.get("name") or model_id),
                                   "provider": provider, "efforts": efforts}

        async with self._client() as client:
            catalog = self._optional_json(await client.get(f"{self.serve_url}/provider", timeout=6))
            if isinstance(catalog, dict):
                connected = catalog.get("connected") or []
                for provider in catalog.get("all") or []:
                    if isinstance(provider, dict) and provider.get("id") in connected:
                        for key, model in (provider.get("models") or {}).items():
                            if isinstance(model, dict):
                                add(str(provider["id"]), key, model)
            raw = self._optional_json(await client.get(f"{self.serve_url}/api/model", timeout=6))
            rows = raw.get("data") if isinstance(raw, dict) else raw
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("enabled", True) and (row.get("type") or "chat") == "chat":
                        add(str(row.get("providerID") or ""), str(row.get("modelID") or row.get("id") or ""), row)
        counts = Counter(row["id"].split("/", 1)[-1] for row in models.values())
        return [{**row, "label": f"{row['provider']} · {row['label']}"}
                if row["provider"] and counts[row["id"].split("/", 1)[-1]] > 1 else row
                for row in models.values()]

    @staticmethod
    def _split_model_id(model_id: str) -> tuple[str, str]:
        if "/" in model_id:
            provider, model = model_id.split("/", 1)
            return provider, model
        return "opencode-go", model_id

    def _validate_model_variant(self, model_id: str, effort: str | None) -> None:
        if not model_id or not effort:
            return
        allowed = self._model_efforts.get(model_id)
        if allowed and effort not in allowed:
            raise ValueError(f"模型 {model_id} 不支持档位 {effort}；可选：{', '.join(sorted(allowed))}")

    def _allowed_session_directory(self, session: dict[str, Any]) -> Path:
        location = session.get("location")
        directory = session.get("directory") or (location.get("directory") if isinstance(location, dict) else None)
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            raise PathOutsideAllowedRootsError("OpenCode session has no verifiable workspace")
        try:
            return ensure_allowed_path(directory, self.allowed_roots)
        except (PathOutsideAllowedRootsError, OSError, ValueError):
            raise PathOutsideAllowedRootsError("OpenCode session is outside the allowed workspace") from None

    async def _session_directory(self, client: httpx.AsyncClient, prefix: str, session_id: str) -> Path:
        if not session_id or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in session_id):
            raise PathOutsideAllowedRootsError("Invalid OpenCode session")
        response = await client.get(f"{self.serve_url}{prefix}/session/{session_id}")
        if response.status_code == 404:
            raise _SessionNotFound("Cannot verify the OpenCode session workspace")
        if response.status_code != 200:
            raise PathOutsideAllowedRootsError("Cannot verify the OpenCode session workspace")
        payload = self._require_json_or_no_content(response)
        details = payload.get("data", payload) if isinstance(payload, dict) else None
        if not isinstance(details, dict) or details.get("id") != session_id:
            raise PathOutsideAllowedRootsError("Cannot verify the OpenCode session workspace")
        return self._allowed_session_directory(details)

    async def list_sessions(self, *, page: int = 1, limit: int = 30) -> list[dict[str, Any]]:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            res = await c.get(f"{self.serve_url}{prefix}/session")
            res.raise_for_status()
            payload = res.json()
            rows = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
            out: list[dict[str, Any]] = []
            for s in rows:
                if not isinstance(s, dict) or not s.get("id"):
                    continue
                try:
                    cwd = self._allowed_session_directory(s)
                except PathOutsideAllowedRootsError:
                    continue
                sid = str(s.get("id"))
                raw_title = str(s.get("title") or "").strip()
                tokens = s.get("tokens")
                if isinstance(tokens, dict):
                    in_tok = int(tokens.get("input") or 0)
                    out_tok = int(tokens.get("output") or 0)
                    # 过滤从未发送过任何消息的空白未命名会话残骸，避免列表出现大量重复的空白「新对话」
                    if in_tok == 0 and out_tok == 0 and (not raw_title or raw_title == sid or raw_title.startswith("ses_")):
                        continue
                if not raw_title or raw_title == sid or raw_title.startswith("ses_"):
                    try:
                        m_res = await c.get(f"{self.serve_url}{prefix}/session/{sid}/message", params={"limit": 10})
                        if m_res.status_code == 200:
                            m_payload = m_res.json()
                            m_rows = m_payload.get("data", []) if isinstance(m_payload, dict) else (
                                m_payload if isinstance(m_payload, list) else []
                            )
                            user_texts = [
                                str(m.get("text") or "").strip()
                                for m in m_rows
                                if isinstance(m, dict) and m.get("type") == "user" and str(m.get("text") or "").strip()
                            ]
                            if user_texts:
                                first_txt = " ".join(user_texts[-1].split())
                                raw_title = f"{first_txt[:22]}…" if len(first_txt) > 22 else first_txt
                                await c.patch(f"{self.serve_url}{prefix}/session/{sid}", json={"title": raw_title})
                    except Exception:
                        pass
                out.append(
                    {
                        "sessionId": sid,
                        "provider": self.provider,
                        "title": raw_title or sid,
                        "cwd": str(cwd),
                        "updatedAt": (s.get("time") or {}).get("updated") or s.get("updatedAt"),
                    }
                )
                if len(out) >= limit:
                    break
            return out

    async def open_session(
        self,
        *,
        cwd: str,
        session_id: str | None = None,
        use_worktree: bool = False,
    ) -> dict[str, Any]:
        if session_id:
            async with self._client() as c:
                prefix = await self._detect_api_prefix(c)
                directory = await self._session_directory(c, prefix, session_id)
            return {"sessionId": session_id, "provider": self.provider, "cwd": str(directory), "title": f"OpenCode ({directory.name})"}
        sid_seed = f"oc-{uuid4().hex[:8]}"
        eff_cwd, wt_path = prepare_session_dir(cwd, self.allowed_roots, session_id=sid_seed, use_worktree=use_worktree)
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            if prefix == "/api":
                res = await c.post(f"{self.serve_url}/api/session", json={"location": {"directory": str(eff_cwd)}})
                raw = self._require_json_or_no_content(res)
                data = raw.get("data", raw) if isinstance(raw, dict) else {}
            else:
                res = await c.post(f"{self.serve_url}/session", params={"directory": str(eff_cwd)})
                data = self._require_json_or_no_content(res)
            if not isinstance(data, dict):
                raise UnsupportedProtocol("OpenCode session creation did not return a session object")
            sid = str(data.get("id") or sid_seed)
            return {"sessionId": sid, "provider": self.provider, "cwd": str(eff_cwd), "worktreePath": wt_path, "title": data.get("title") or sid}

    @staticmethod
    def _orch_session_result(payload: Any) -> dict[str, Any]:
        details = payload.get("data", payload) if isinstance(payload, dict) else None
        if not isinstance(details, dict):
            raise UnsupportedProtocol("OpenCode did not attest its isolated session")
        return details

    def _orch_checkout(self, raw: str) -> Path:
        if not Path(raw).is_absolute():
            raise PathOutsideAllowedRootsError("The isolated OpenCode checkout is not absolute")
        expected = ensure_allowed_path(raw, self.allowed_roots)
        if expected != Path(raw) or not expected.is_dir():
            raise PathOutsideAllowedRootsError("The isolated OpenCode checkout changed or is missing")
        return expected

    def _attest_orch_session(self, details: dict[str, Any], expected: Path, session_id: str | None = None) -> str:
        sid = details.get("id")
        location = details.get("location")
        if (not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", sid)
                or (session_id is not None and sid != session_id) or not isinstance(location, dict)
                or details.get("parentID") or location.get("workspaceID")):
            raise UnsupportedProtocol("OpenCode did not attest its isolated session")
        actual = location.get("directory")
        if (not isinstance(actual, str) or self._orch_checkout(actual) != expected
                or ("directory" in details and details["directory"] is not None and (
                    not isinstance(details["directory"], str) or self._orch_checkout(details["directory"]) != expected
                ))):
            raise PathOutsideAllowedRootsError("OpenCode did not bind to the expected worktree")
        return sid

    async def _read_orch_session(self, c: httpx.AsyncClient, session_id: str, expected: Path) -> dict[str, Any]:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", session_id):
            raise UnsupportedProtocol("OpenCode did not attest its isolated session")
        # Don't send a directory override on verification: the server must
        # return the real persisted location for this ID, not echo our input.
        response = await c.get(f"{self.serve_url}/api/session/{session_id}")
        if response.status_code != 200:
            raise UnsupportedProtocol("OpenCode could not verify its isolated session")
        details = self._orch_session_result(self._require_json_or_no_content(response))
        self._attest_orch_session(details, expected, session_id)
        return details

    async def _set_orch_model(
        self, c: httpx.AsyncClient, session_id: str, cwd: Path, model: dict[str, Any],
    ) -> None:
        location = {"location[directory]": str(cwd)}
        response = await c.get(f"{self.serve_url}/api/model", params=location, timeout=8)
        raw = self._optional_json(response)
        rows = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(rows, list) or not any(
            isinstance(row, dict) and row.get("enabled", True) and (row.get("type") or "chat") == "chat"
            and row.get("providerID") == model["providerID"] and (row.get("modelID") or row.get("id")) == model["id"]
            for row in rows
        ):
            raise OpenCodeOrchModelUnavailable("Requested OpenCode model is unavailable in the isolated runtime")
        response = await c.post(
            f"{self.serve_url}/api/session/{session_id}/model", params=location, json={"model": model},
        )
        if not response.is_success:
            raise OpenCodeOrchModelUnavailable("OpenCode refused the requested model")
        self._require_json_or_no_content(response)

    async def _require_orch_v2(self, c: httpx.AsyncClient) -> None:
        if await self._detect_generation(c) != "2.x":
            raise UnsupportedProtocol("Isolated OpenCode requires its native 2.x protocol")

    async def open_orch_session(self, *, cwd: str) -> dict[str, Any]:
        expected = self._orch_checkout(cwd)
        async with self._isolated_client() as c:
            await self._require_orch_v2(c)
            response = await c.post(f"{self.serve_url}/api/session", json={"location": {"directory": str(expected)}})
            details = self._orch_session_result(self._require_json_or_no_content(response))
            sid = self._attest_orch_session(details, expected)
            await self._read_orch_session(c, sid, expected)
            return {"sessionId": sid, "provider": self.provider, "cwd": str(expected),
                    "title": details.get("title") or f"OpenCode ({expected.name})"}

    async def fork_session(
        self, *, session_id: str, message_id: str | None = None, name: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            if prefix == "/api":
                return None
            try:
                directory = await self._session_directory(c, prefix, session_id)
            except (_SessionNotFound, UnsupportedProtocol):
                return None
            res = await c.post(
                f"{self.serve_url}/session/{session_id}/fork",
                params={"directory": str(directory)},
                json={"messageID": message_id} if message_id else {},
            )
            data = self._optional_json(res)
        if not isinstance(data, dict) or not (new_id := data.get("id")):
            return None
        return {
            "sessionId": new_id,
            "provider": self.provider,
            "sourceSessionId": session_id,
            "title": data.get("title") or name or new_id,
            "cwd": data.get("directory") or str(directory),
        }

    async def set_session_model(self, *, session_id: str, model_id: str) -> dict[str, Any] | None:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            if prefix != "/api":
                return None
            await self._session_directory(c, prefix, session_id)
            provider, model = self._split_model_id(model_id)
            res = await c.post(
                f"{self.serve_url}{prefix}/session/{session_id}/model",
                json={"model": {"providerID": provider, "id": model}},
            )
            self._require_json_or_no_content(res)
        return {"currentModel": model_id}

    async def get_todo(self, *, session_id: str) -> list[dict[str, Any]] | None:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            directory = await self._session_directory(c, prefix, session_id)
            path = f"/session/{session_id}/todo"
            prefixes = (prefix, "") if prefix == "/api" else ("",)
            for candidate in prefixes:
                params = None if candidate else {"directory": str(directory)}
                res = await c.get(f"{self.serve_url}{candidate}{path}", params=params)
                payload = self._optional_json(res)
                rows = payload.get("data") if isinstance(payload, dict) else payload
                if isinstance(rows, list):
                    break
            else:
                return None

        statuses = {
            "in_progress": "in_progress", "in-progress": "in_progress", "running": "in_progress",
            "done": "completed", "completed": "completed",
            "cancelled": "cancelled", "canceled": "cancelled", "skipped": "cancelled",
        }
        todos: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            content = next((value.strip() for value in (row.get("content"), row.get("title"), row.get("text"))
                            if isinstance(value, str) and value.strip()), "")
            if not content:
                continue
            item_id = row.get("id")
            if type(item_id) is not int and not (isinstance(item_id, str) and item_id.strip()):
                item_id = index
            status = row.get("status")
            priority = row.get("priority")
            todos.append({
                "id": str(item_id),
                "content": content,
                "status": statuses.get(status.strip().lower(), "pending") if isinstance(status, str) else "pending",
                **({"priority": priority} if priority in ("high", "medium", "low") else {}),
            })
        return todos

    async def _history_items(self, session_id: str, limit: int, *, exact_limit: bool = False) -> list[dict[str, Any]]:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            directory = await self._session_directory(c, prefix, session_id)
            fetch_limit = max(limit * 3, 120) if prefix == "/api" and not exact_limit else limit
            params = {"limit": fetch_limit, **({"directory": str(directory)} if not prefix else {})}
            res = await c.get(f"{self.serve_url}{prefix}/session/{session_id}/message", params=params)
            if res.status_code != 200:
                return []
            payload = res.json()
            raw_items = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
            items = [m for m in raw_items if isinstance(m, dict)]

            # OpenCode v2 `/api/session/{id}/message` 默认按时间倒序（最新在前）返回，需按时间正序还原对话流
            ts_list: list[float] = []
            for m in items:
                tm = m.get("time") if isinstance(m.get("time"), dict) else (
                    (m.get("info") or {}).get("time") if isinstance(m.get("info"), dict) else None
                )
                if isinstance(tm, dict) and isinstance(tm.get("created"), (int, float)):
                    ts_list.append(float(tm["created"]))
            if len(ts_list) >= 2 and ts_list[0] > ts_list[-1]:
                items.reverse()
            return items

    def _context_usage(self, message: dict[str, Any], fallback_model: str = "") -> dict[str, Any] | None:
        tokens = message.get("tokens")
        if not isinstance(tokens, dict):
            return None
        counts = extract_usage_counts(tokens)
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        used = (counts["inputTokens"] + counts["outputTokens"] + counts["reasoningTokens"]
                + counts["cachedInputTokens"] + safe_token_int(cache.get("write")))
        if used <= 0:
            return None
        model = message.get("model")
        provider = message.get("providerID")
        model_id = message.get("modelID")
        if isinstance(model, dict):
            provider = model.get("providerID") or provider
            model_id = model.get("modelID") or model.get("id") or model_id
        elif isinstance(model, str):
            model_id = model_id or model
        if isinstance(model_id, str) and "/" in model_id:
            model_name = model_id
        elif provider and model_id:
            model_name = f"{provider}/{model_id}"
        elif fallback_model and (not model_id or model_id == fallback_model.rsplit("/", 1)[-1]):
            model_name = fallback_model
        else:
            model_name = str(model_id or "")
        capacity = self._model_context_windows.get(model_name)
        return {"usedTokens": used, "source": "last-request",
                **({"capacityTokens": capacity} if capacity else {}),
                **({"model": model_name} if model_name else {})}

    async def _context_usage_from_items(
        self, items: list[Any], *, stop_at_compaction: bool,
    ) -> dict[str, Any] | None:
        for message in reversed(items):
            if not isinstance(message, dict):
                continue
            if stop_at_compaction and _opencode_compaction(message):
                return None
            info = message.get("info") if isinstance(message.get("info"), dict) else message
            if (info.get("role") or info.get("type")) != "assistant" or info.get("error") or info.get("summary"):
                continue
            usage = self._context_usage(info)
            if usage:
                if usage.get("model") and not usage.get("capacityTokens"):
                    try:
                        await self.list_models()
                    except (httpx.HTTPError, ValueError):
                        return usage
                    return self._context_usage(info)
                return usage
        return None

    async def get_context_usage(self, *, session_id: str) -> dict[str, Any] | None:
        active_items = None
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            if prefix == "/api":
                await self._session_directory(c, prefix, session_id)
                try:
                    res = await c.get(f"{self.serve_url}{prefix}/session/{session_id}/context", timeout=4)
                    payload = self._optional_json(res)
                    active_items = payload.get("data") if isinstance(payload, dict) else payload
                except httpx.HTTPError:
                    pass
        if isinstance(active_items, list):
            usage = await self._context_usage_from_items(active_items, stop_at_compaction=False)
            if usage is not None:
                return usage
        items = await self._history_items(session_id, limit=24)
        return await self._context_usage_from_items(items, stop_at_compaction=True)

    async def get_history(self, *, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        items = await self._history_items(session_id, limit)
        seen_compactions = self._seen_compactions.setdefault(session_id, set())
        if items:
            out: list[dict[str, Any]] = []
            for msg in items:
                boundary = _opencode_compaction(msg)
                if boundary:
                    seen_compactions.add(boundary["id"])
                    out.append(boundary)
                    continue
                # OpenCode v2 消息结构：{type: "user"|"assistant"|"idle", text?, content?: [...]}
                if "type" in msg and "info" not in msg:
                    mtype = msg.get("type")
                    if mtype == "user":
                        user_entry: dict[str, Any] = {"role": "user", "text": str(msg.get("text") or "")}
                        user_media = _extract_content_media(msg.get("content") or msg.get("files"))
                        if user_media:
                            user_entry["media"] = user_media
                        out.append(user_entry)
                    elif mtype == "assistant":
                        t_chunks: list[str] = []
                        r_chunks: list[str] = []
                        t_calls: list[dict[str, Any]] = []
                        ordered_parts: list[dict[str, Any]] = []
                        step_media: list[dict[str, Any]] = []
                        raw_content = msg.get("content") or []
                        step_media.extend(_extract_content_media(raw_content))
                        for p in raw_content:
                            if not isinstance(p, dict):
                                continue
                            ptype = p.get("type")
                            if ptype == "text":
                                txt_val = str(p.get("text") or "")
                                t_chunks.append(txt_val)
                                if txt_val:
                                    ordered_parts.append({"type": "text", "text": txt_val})
                            elif ptype == "reasoning":
                                r_val = str(p.get("text") or "")
                                r_chunks.append(r_val)
                                if r_val:
                                    ordered_parts.append({"type": "thought", "text": r_val})
                            elif ptype == "tool":
                                tp = _extract_opencode_tool_payload(p)
                                tc = {"id": tp["callId"], **tp}
                                t_calls.append(tc)
                                ordered_parts.append({"type": "tool", **tc})
                                if isinstance(tp.get("media"), list):
                                    step_media.extend(tp["media"])
                        # OpenCode v2 同一轮助手回复的多步工具调用会拆为多条连续 assistant 记录，自动归并为单条气泡
                        if out and out[-1].get("role") == "assistant":
                            prev = out[-1]
                            add_txt = "".join(t_chunks)
                            if add_txt:
                                prev["text"] = f"{prev['text']}\n\n{add_txt}" if prev.get("text") else add_txt
                            if r_chunks:
                                add_r = "\n".join(r_chunks)
                                prev["thought"] = f"{prev['thought']}\n{add_r}" if prev.get("thought") else add_r
                            if t_calls:
                                prev["toolCalls"] = [*(prev.get("toolCalls") or []), *t_calls]
                            if ordered_parts:
                                prev["parts"] = [*(prev.get("parts") or []), *ordered_parts]
                            if step_media:
                                prev["media"] = [*(prev.get("media") or []), *step_media]
                        else:
                            entry: dict[str, Any] = {"role": "assistant", "text": "".join(t_chunks)}
                            if r_chunks:
                                entry["thought"] = "\n".join(r_chunks)
                            if t_calls:
                                entry["toolCalls"] = t_calls
                            if ordered_parts:
                                entry["parts"] = ordered_parts
                            if step_media:
                                entry["media"] = step_media
                            out.append(entry)
                    continue

                info = msg.get("info") or {}
                parts = msg.get("parts") or []
                if info.get("summary") is True or (
                    info.get("role") == "user" and parts and all(
                        isinstance(part, dict) and part.get("type") == "compaction" for part in parts
                    )
                ):
                    continue
                text_chunks: list[str] = []
                thought_chunks: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                ordered_v1: list[dict[str, Any]] = []
                v1_media: list[dict[str, Any]] = _extract_content_media(parts)
                for p in parts:
                    if not isinstance(p, dict) or p.get("synthetic"):
                        continue
                    ptype = p.get("type")
                    if ptype == "text":
                        txt_val = str(p.get("text") or "")
                        text_chunks.append(txt_val)
                        if txt_val:
                            ordered_v1.append({"type": "text", "text": txt_val})
                    elif ptype == "reasoning":
                        r_val = str(p.get("text") or "")
                        thought_chunks.append(r_val)
                        if r_val:
                            ordered_v1.append({"type": "thought", "text": r_val})
                    elif ptype == "tool":
                        tp = _extract_opencode_tool_payload(p)
                        tc = {"id": tp["callId"], **tp}
                        tool_calls.append(tc)
                        ordered_v1.append({"type": "tool", **tc})
                        if isinstance(tp.get("media"), list):
                            v1_media.extend(tp["media"])
                entry_v1: dict[str, Any] = {
                    "role": info.get("role", "assistant"),
                    "text": "".join(text_chunks),
                }
                if thought_chunks:
                    entry_v1["thought"] = "".join(thought_chunks)
                if tool_calls:
                    entry_v1["toolCalls"] = tool_calls
                if ordered_v1 and entry_v1["role"] == "assistant":
                    entry_v1["parts"] = ordered_v1
                if v1_media:
                    entry_v1["media"] = v1_media
                out.append(entry_v1)
            return out[-limit:]
        return []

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
        try:
            await self._send_prompt_impl(
                session_id=session_id,
                text=text,
                request_id=request_id,
                emit=emit,
                request_approval=request_approval,
                attachments=attachments,
                options=options,
            )
        except Exception:
            self.metrics.inc("prompt_failures")
            raise
        finally:
            self.metrics.observe("prompt_duration_ms", (time.monotonic() - started) * 1000)

    async def _send_prompt_impl(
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
        run_id = request_id
        raw_checkout = (options or {}).get("_orchWorktreeCwd")
        checkout = self._orch_checkout(raw_checkout) if raw_checkout is not None else None
        client = self._isolated_client if checkout is not None else self._client
        async with client() as c:
            # Refresh the release for each write. A separately managed server
            # can be replaced between probe/open and its first prompt.
            generation, release = await self._observe_release(c)
            if generation is None:
                raise UnsupportedProtocol("无法验证 OpenCode 服务器协议；本次未提交提示")
            self._generation = generation
            receipt_protocol = generation == "2.x" and self._v2_receipt_protocol(release)
            if checkout is not None:
                if generation != "2.x":
                    raise UnsupportedProtocol("Isolated OpenCode requires its native 2.x protocol")
                await self._read_orch_session(c, session_id, checkout)
                prefix, directory = "/api", checkout
            else:
                prefix = "/api" if generation == "2.x" else ""
                directory = await self._session_directory(c, prefix, session_id)
            if prefix == "/api":
                try:
                    await self._send_prompt_v2(
                        c,
                        session_id=session_id,
                        text=text,
                        request_id=request_id,
                        run_id=run_id,
                        emit=emit,
                        request_approval=request_approval,
                        attachments=attachments,
                        options=options,
                        worktree_cwd=checkout,
                        receipt_protocol=receipt_protocol,
                    )
                finally:
                    self._global_forms.pop(session_id, None)
                return

            extra_attachments: list[dict[str, Any]] = []
            file_parts: list[dict[str, Any]] = []
            for att in attachments or []:
                lp = att.get("localPath") if isinstance(att, dict) else None
                if lp:
                    file_parts.append({
                        "type": "file",
                        "mime": str(att.get("mime") or "application/octet-stream"),
                        "filename": str(att.get("fileName") or Path(str(lp)).name),
                        "url": Path(str(lp)).as_uri(),
                    })
                else:
                    extra_attachments.append(att)
            prompt_text = merge_prompt_with_attachments(text, extra_attachments)
            payload: dict[str, Any] = {"parts": [{"type": "text", "text": prompt_text}, *file_parts]}
            if options and options.get("model"):
                provider, model = self._split_model_id(options["model"])
                payload["model"] = {"providerID": provider, "modelID": model}
                if options.get("effort"):
                    self._validate_model_variant(f"{provider}/{model}", options["effort"])
                    payload["variant"] = options["effort"]
            await self._send_prompt_v1(
                c, session_id=session_id, request_id=request_id, directory=directory,
                original_text=text, payload=payload, options=options, emit=emit, request_approval=request_approval,
            )

    async def _reply_to_permission(
        self, client: httpx.AsyncClient, prefix: str, session_id: str, perm_id: str,
        data: dict[str, Any], approve: ApprovalCallback, *, params: dict[str, str] | None = None,
    ) -> None:
        self.metrics.inc("permission_requests")
        if re.fullmatch(r"[A-Za-z0-9_-]+", perm_id) is None:
            logger.warning("OpenCode permission request has an invalid ID")
            return
        decision = await approve(session_id, perm_id, _permission_description(data, prefix), "medium")
        reply = {"allow_once": "once", "allow_session": "always"}.get(decision, "reject")
        path = _permission_reply_path(prefix, session_id, perm_id)
        response = await client.post(f"{self.serve_url}{path}", params=params, json={"reply": reply})
        if response.status_code == 404:
            logger.info("OpenCode permission %s no longer exists in session %s", perm_id, session_id)
            return
        self._require_json_or_no_content(response)

    async def _send_prompt_v1(
        self, c: httpx.AsyncClient, *, session_id: str, request_id: str, directory: Path,
        original_text: str, payload: dict[str, Any], options: dict[str, str] | None,
        emit: EventEmitter, request_approval: ApprovalCallback,
    ) -> None:
        run_id = request_id
        prompt_text = payload["parts"][0]["text"]
        text = original_text
        location = {"directory": str(directory)}
        history_url = f"{self.serve_url}/session/{session_id}/message"
        scoped = {"sessionId": session_id, "runId": run_id, "requestId": request_id}
        role_by_msg_id: dict[str, str] = {}
        text_part_types: dict[str, str] = {}
        seen_part_text: dict[str, str] = {}
        seen_part_reasoning: dict[str, str] = {}
        seen_tool_sig: dict[str, str] = {}
        seen_usage: dict[str, dict[str, int]] = {}
        seen_permissions: set[str] = set()

        async def history(limit: int = 24) -> list[dict[str, Any]] | None:
            raw = self._optional_json(await c.get(history_url, params={**location, "limit": limit}, timeout=6))
            return [row for row in raw if isinstance(row, dict) and isinstance(row.get("info"), dict)] if isinstance(raw, list) else None

        async def session_state() -> str | None:
            states = self._optional_json(await c.get(f"{self.serve_url}/session/status", params=location, timeout=6))
            state = states.get(session_id) if isinstance(states, dict) else None
            return state.get("type") if isinstance(state, dict) else None

        try:
            before = await history()
        except httpx.TransportError:
            before = None
        baseline = {str(row["info"]["id"]) for row in before or [] if row["info"].get("id")}
        seen_compactions: set[str] = set()
        seen_context: dict[str, dict[str, Any]] = {}

        async def consume(evt: dict[str, Any]) -> bool:
            etype = evt.get("type")
            props = evt.get("properties") or {}
            if etype == "session.compacted" and props.get("sessionID") == session_id:
                try:
                    rows = await history(8)
                except httpx.TransportError:
                    rows = None
                for message in rows or []:
                    if str(message["info"].get("id")) in baseline:
                        continue
                    boundary = _opencode_compaction(message, event_id=evt.get("id"))
                    if boundary and boundary["id"] not in seen_compactions:
                        seen_compactions.add(boundary["id"])
                        await emit({**compaction_frame(boundary), **scoped})
            if etype == "message.part.updated":
                part = props.get("part") or {}
                if part.get("sessionID") != session_id or part.get("synthetic"):
                    return False
                msg_id = str(part.get("messageID") or "")
                if msg_id and msg_id in baseline:
                    return False
                msg_role = role_by_msg_id.get(msg_id)
                if msg_role == "user":
                    return False
                ptype = str(part.get("type") or "text")
                part_id = str(part.get("id") or f"{msg_id}:{ptype}")
                # 若用户消息回显早于 message.updated 到达且原文完全一致，提前识别为 user 跳过
                if msg_role is None and ptype == "text" and not props.get("delta"):
                    raw_txt = str(part.get("text") or "").strip()
                    if raw_txt and raw_txt in (prompt_text.strip(), text.strip()):
                        if msg_id:
                            role_by_msg_id[msg_id] = "user"
                        return False
                if part.get("id") and ptype in ("text", "reasoning"):
                    text_part_types[part_id] = ptype
                if ptype == "text":
                    chunk = _extract_incremental_text(seen_part_text, part_id, props.get("delta"), part.get("text"))
                    if chunk:
                        await emit({"type": "TextDelta", "text": chunk, **scoped})
                elif ptype == "reasoning":
                    if msg_id:
                        role_by_msg_id[msg_id] = "assistant"
                    chunk = _extract_incremental_text(seen_part_reasoning, part_id, props.get("delta"), part.get("text"))
                    if chunk:
                        await emit({"type": "ThoughtDelta", "text": chunk, **scoped})
                elif ptype == "tool":
                    if msg_id:
                        role_by_msg_id[msg_id] = "assistant"
                    tp = _extract_opencode_tool_payload(part)
                    sig = f"{tp['status']}:{len(tp.get('output') or '')}:{bool(tp.get('error'))}:{len(tp.get('media') or [])}"
                    if seen_tool_sig.get(part_id) != sig:
                        seen_tool_sig[part_id] = sig
                        await emit(
                            build_tool_call_update(
                                session_id=session_id,
                                run_id=run_id,
                                request_id=request_id,
                                call_id=tp["callId"],
                                name=tp["name"],
                                status=tp["status"],
                                title=tp["title"],
                                tool_input=tp["input"],
                                output=tp["output"],
                                error=tp["error"],
                                duration_ms=tp["durationMs"],
                                media=tp.get("media"),
                            )
                        )
                    t_input = tp.get("input")
                    if tp["name"].lower() in ("todowrite", "todo_write", "todo") and isinstance(t_input, dict) and isinstance(t_input.get("todos"), list):
                        await emit(build_todo_updated_event(session_id=session_id, run_id=run_id, request_id=request_id, items=t_input["todos"]))
            elif etype == "message.part.delta":
                if props.get("sessionID") != session_id or props.get("field") != "text":
                    return False
                part_id = str(props.get("partID") or "")
                part_type = text_part_types.get(part_id)
                if not part_type or role_by_msg_id.get(str(props.get("messageID") or "")) == "user":
                    return False
                cache = seen_part_text if part_type == "text" else seen_part_reasoning
                chunk = _extract_incremental_text(cache, part_id, props.get("delta"), None)
                if chunk:
                    event_type = "TextDelta" if part_type == "text" else "ThoughtDelta"
                    await emit({"type": event_type, "text": chunk, **scoped})
            elif etype == "message.updated":
                info = props.get("info") if isinstance(props.get("info"), dict) else props
                if isinstance(info, dict) and info.get("sessionID") == session_id:
                    if str(info.get("id") or "") in baseline:
                        return False
                    if info.get("id") and info.get("role"):
                        role_by_msg_id[str(info["id"])] = str(info["role"])
                    if info.get("error"):
                        message, code = _failure_from_error(info.get("error"))
                        await emit({"type": "Failed", "provider": self.provider, "sessionId": session_id,
                                    "runId": run_id, "requestId": request_id, "code": code, "message": message})
                        return True
                    if info.get("role", "assistant") == "assistant" and isinstance(info.get("tokens"), dict):
                        counts = extract_usage_counts(info["tokens"])
                        usage_id = str(info.get("id") or "")
                        context = self._context_usage(info, (options or {}).get("model") or "")
                        if context and not info.get("summary") and seen_context.get(usage_id) != context:
                            seen_context[usage_id] = context
                            await emit({**scoped, "type": "ContextUsage", "contextUsage": context})
                        if sum(counts.values()) > 0 and seen_usage.get(usage_id) != counts:
                            seen_usage[usage_id] = counts
                            await emit(
                                build_token_usage_event(
                                    session_id=session_id,
                                    run_id=run_id,
                                    request_id=request_id,
                                    message_id=str(info.get("id") or "") or None,
                                    scope="turn",
                                    input_tokens=counts["inputTokens"],
                                    cached_input_tokens=counts["cachedInputTokens"],
                                    output_tokens=counts["outputTokens"],
                                    reasoning_tokens=counts["reasoningTokens"],
                                    total_tokens=counts["totalTokens"],
                                    model=str(info.get("modelID") or (options or {}).get("model") or "") or None,
                                    source="exact",
                                )
                            )
            elif etype == "permission.asked" and props.get("sessionID") == session_id:
                perm_id = str(props.get("id") or "")
                if not perm_id or perm_id in seen_permissions:
                    return False
                seen_permissions.add(perm_id)
                await self._reply_to_permission(c, "", session_id, perm_id, props, request_approval, params=location)
            elif etype == "question.asked" and props.get("sessionID") == session_id:
                form_id = props.get("id")
                questions = props.get("questions")
                if form_id and isinstance(questions, list) and questions:
                    await emit({
                        "type": "FormRequest", **scoped, "formId": form_id,
                        "title": questions[0].get("header") or "需要补充确认信息",
                        "fields": _question_fields(questions),
                    })
            elif etype in ("question.replied", "question.rejected") and props.get("sessionID") == session_id:
                if props.get("requestID"):
                    await emit({
                        "type": "FormResolved", **scoped, "formId": props["requestID"],
                        "cancelled": etype == "question.rejected",
                    })
            elif etype == "session.error" and props.get("sessionID") == session_id:
                # opencode 把模型/额度/上游错误只发在这里（例如 402 Insufficient balance）。
                # 不转成 Failed 的话，节点会一直等 session.idle，前端就是永远空白的气泡。
                message, code = _failure_from_error(props.get("error"))
                await emit({"type": "Failed", "provider": self.provider, "sessionId": session_id,
                            "runId": run_id, "requestId": request_id, "code": code, "message": message})
                return True
            return False

        async def recover(*, live_stream: bool, idle: bool = False) -> tuple[bool, str]:
            if before is None:
                return False, ""
            rows = await history()
            if rows is None:
                return False, ""
            user_ids: set[str] = set()
            for row in rows:
                info = row["info"]
                parts = [part for part in row.get("parts", []) if isinstance(part, dict)]
                if info.get("role") != "user" or not info.get("id") or str(info["id"]) in baseline:
                    continue
                sent_text = "".join(str(part.get("text") or "") for part in parts if part.get("type") == "text")
                if sent_text.strip() == prompt_text.strip():
                    user_ids.add(str(info["id"]))
            if len(user_ids) != 1:
                return False, ""
            replies = [row for row in rows if row["info"].get("role") == "assistant"
                       and str(row["info"].get("parentID") or "") in user_ids]
            if not replies:
                return False, ""
            replies.sort(key=lambda row: (row["info"].get("time") or {}).get("created", 0))
            last = replies[-1]["info"]
            finish = last.get("finish")
            completed = bool(idle or last.get("error") or ((last.get("time") or {}).get("completed") and
                              finish not in ("tool-calls", "tool_calls", "unknown")))
            if not completed and finish not in ("tool-calls", "tool_calls", "unknown"):
                completed = await session_state() == "idle"
            # Do not repeat incremental SSE deltas while the stream can still deliver them.
            if completed or not live_stream:
                for row in replies:
                    info = {"sessionID": session_id, **row["info"]}
                    if await consume({"type": "message.updated", "properties": {"info": info}}):
                        return True, ""
                    for part in row.get("parts", []):
                        if isinstance(part, dict):
                            await consume({"type": "message.part.updated", "properties": {"part": {
                                "sessionID": session_id, "messageID": info.get("id"), **part,
                            }}})
            if completed:
                await emit({"type": "Completed", **scoped})
                return True, ""
            return False, json.dumps(replies, ensure_ascii=False, sort_keys=True)

        async with AsyncExitStack() as stack:
            try:
                response = await stack.enter_async_context(c.stream("GET", f"{self.serve_url}/event", params=location))
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code in (401, 403):
                response.raise_for_status()
            lines = (
                response.aiter_lines()
                if response is not None and response.is_success
                and "text/event-stream" in response.headers.get("content-type", "")
                else None
            )
            # Connect the event stream before sending. History is read-only recovery for this one POST.
            response = await c.post(f"{self.serve_url}/session/{session_id}/prompt_async", params=location, json=payload)
            self._require_json_or_no_content(response)
            await emit({"type": "Accepted", "provider": self.provider, **scoped})

            last_progress = time.monotonic()
            next_poll = last_progress + (2.0 if lines else 0.0)
            last_history = ""
            pending = asyncio.create_task(anext(lines)) if lines else None
            try:
                while True:
                    if time.monotonic() - last_progress >= _QUIET_TURN_SECONDS:
                        try:
                            state = await session_state()
                        except httpx.TransportError:
                            state = None
                        except httpx.HTTPStatusError as error:
                            if error.response.status_code < 500:
                                raise
                            state = None
                        if state not in ("busy", "retry"):
                            break
                        last_progress = time.monotonic()
                    delay = max(0.0, next_poll - time.monotonic())
                    if pending:
                        finished, _ = await asyncio.wait((pending,), timeout=delay)
                        if finished:
                            try:
                                line = pending.result()
                            except (StopAsyncIteration, httpx.TransportError):
                                pending = None
                                next_poll = time.monotonic()
                            else:
                                pending = asyncio.create_task(anext(lines))
                                if line.startswith("data:"):
                                    try:
                                        event = json.loads(line[5:].strip())
                                    except ValueError:
                                        event = None
                                    if isinstance(event, dict):
                                        properties = event.get("properties") or {}
                                        if isinstance(properties, dict):
                                            data = properties.get("part") or properties.get("info") or properties
                                            if isinstance(data, dict) and data.get("sessionID") == session_id:
                                                last_progress = time.monotonic()
                                            if event.get("type") == "session.idle" and properties.get("sessionID") == session_id:
                                                try:
                                                    terminal, _ = await recover(live_stream=False, idle=True)
                                                except httpx.TransportError:
                                                    terminal = False
                                                if terminal:
                                                    return
                                                if seen_part_text or seen_tool_sig or seen_usage:
                                                    await emit({"type": "Completed", **scoped})
                                                    return
                                            if await consume(event):
                                                return
                    elif delay:
                        await asyncio.sleep(delay)

                    if time.monotonic() >= next_poll:
                        try:
                            terminal, signature = await recover(live_stream=pending is not None)
                            if terminal:
                                return
                            if signature and signature != last_history:
                                last_history = signature
                                last_progress = time.monotonic()
                            if pending is None or time.monotonic() - last_progress >= 2.0:
                                permissions = self._optional_json(await c.get(f"{self.serve_url}/permission", params=location, timeout=6))
                                if isinstance(permissions, list):
                                    for permission in permissions:
                                        if isinstance(permission, dict) and permission.get("sessionID") == session_id and permission.get("id") not in seen_permissions:
                                            await consume({"type": "permission.asked", "properties": permission})
                                            last_progress = time.monotonic()
                        except (httpx.TransportError, httpx.HTTPStatusError) as error:
                            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500:
                                raise
                        next_poll = time.monotonic() + 2.0
            finally:
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        await emit({"type": "Failed", "code": "timeout", "message": "未收到当前 OpenCode 回合的结束状态", **scoped})

    async def _reconcile_v2_terminal(
        self, client: httpx.AsyncClient, *, session_id: str, after: int | None,
    ) -> dict[str, Any] | None:
        self.metrics.inc("stream_reconciles")
        params = {"limit": "100"}
        if type(after) is int and after > 0:
            params["after"] = str(after)
        try:
            response = await client.get(f"{self.serve_url}/api/session/{session_id}/history", params=params, timeout=6)
            payload = self._optional_json(response)
        except Exception:
            return None

        events = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(events, list):
            return None
        for event in reversed(events):
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "session.execution.succeeded":
                return {"status": "succeeded"}
            if etype == "session.execution.failed":
                data = event.get("data")
                return {"status": "failed", "error": data.get("error") if isinstance(data, dict) else None}
            if etype == "session.execution.interrupted":
                return {"status": "interrupted"}
        return None

    @staticmethod
    def _inbox_receipt(raw: Any, session_id: str) -> str | None:
        item = raw.get("data") if isinstance(raw, dict) else None
        if (not isinstance(item, dict) or item.get("sessionID") != session_id
                or item.get("type") != "user"):
            return None
        ident = item.get("id")
        return ident if isinstance(ident, str) and re.fullmatch(r"msg_[A-Za-z0-9_-]{1,251}", ident) else None

    @staticmethod
    def _receipt_projection(rows: list, inbox_id: str) -> dict[str, Any] | None:
        # OpenCode 2.4.4 projects the delivered user row using exactly the
        # ID returned by POST. Match it, not text, latest idle, or clock time.
        if not all(isinstance(row, dict) for row in rows):
            return None
        at = [i for i, row in enumerate(rows) if row.get("id") == inbox_id and row.get("type") == "user"]
        if len(at) != 1:
            return None
        text = {}
        assistant_completed = False
        for row in reversed(rows[:at[0]]):  # Read chronologically from that exact user row.
            kind = row.get("type")
            if kind == "idle":
                status = row.get("outcome")
                if status in ("failed", "interrupted") or (status == "succeeded" and assistant_completed):
                    return {"status": status, "error": row.get("error"), "text": text}
                return None
            if kind != "assistant":
                # Another user/synthetic input, or an unknown boundary, came
                # first. Never assign a session-level terminal to this receipt.
                return None
            rid, content = row.get("id"), row.get("content")
            if not isinstance(rid, str) or not isinstance(content, list) or rid in text:
                return None
            stamp = row.get("time")
            assistant_completed = (isinstance(stamp, dict) and type(stamp.get("completed")) is int
                                   and stamp["completed"] > 0 and not row.get("error"))
            text[rid] = "".join(part["text"] for part in content if isinstance(part, dict)
                                and part.get("type") == "text" and isinstance(part.get("text"), str))
        return None

    async def _reconcile_v2_receipt(
        self, client: httpx.AsyncClient, *, session_id: str, inbox_id: str, location: dict | None,
    ) -> dict[str, Any] | None:
        self.metrics.inc("stream_reconciles")
        params = {**(location or {}), "order": "desc", "limit": str(_V2_RECEIPT_PAGE)}
        deadline = time.monotonic() + _V2_RECEIPT_SECONDS
        # One admitted prompt, bounded read-only recovery. This never retries
        # POST, changes delivery, or infers success from session idle alone.
        while True:
            try:
                response = await client.get(f"{self.serve_url}/api/session/{session_id}/message",
                                            params=params, timeout=min(3, max(0.1, deadline - time.monotonic())))
                payload = self._optional_json(response)
            except (httpx.HTTPError, ValueError):
                return None
            rows = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > _V2_RECEIPT_PAGE:
                return None
            if result := self._receipt_projection(rows, inbox_id):
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.35, remaining))

    @staticmethod
    async def _v2_event_lines(stream: httpx.Response):
        try:
            async for line in stream.aiter_lines():
                yield line
        except httpx.TransportError:
            # Lost SSE transport is a read failure, not permission to resend
            # the already admitted prompt. Reconcile via read-only endpoints.
            return

    async def _send_prompt_v2(
        self,
        c: httpx.AsyncClient,
        *,
        session_id: str,
        text: str,
        request_id: str,
        run_id: str,
        emit: EventEmitter,
        request_approval: ApprovalCallback,
        attachments: list[dict[str, Any]] | None = None,
        options: dict[str, str] | None = None,
        worktree_cwd: Path | None = None,
        receipt_protocol: bool = False,
    ) -> None:
        if options and options.get("agent"):
            a_res = await c.post(
                f"{self.serve_url}/api/session/{session_id}/agent",
                json={"agent": options["agent"]},
            )
            self._require_json_or_no_content(a_res)
        pinned_model = None
        if options and options.get("model"):
            provider, model = self._split_model_id(options["model"])
            model_obj = {"providerID": provider, "id": model}
            if options.get("effort"):
                self._validate_model_variant(f"{provider}/{model}", options["effort"])
                model_obj["variant"] = options["effort"]
            if worktree_cwd is not None:
                await self._set_orch_model(c, session_id, worktree_cwd, model_obj)
                pinned_model = model_obj
            else:
                m_res = await c.post(f"{self.serve_url}/api/session/{session_id}/model", json={"model": model_obj})
                self._require_json_or_no_content(m_res)

        v2_files: list[dict[str, Any]] = []
        extra_attachments: list[dict[str, Any]] = []
        for att in attachments or []:
            lp = att.get("localPath") if isinstance(att, dict) else None
            if lp and Path(str(lp)).is_file():
                v2_files.append(
                    {
                        "uri": Path(str(lp)).as_uri(),
                        "name": str(att.get("fileName") or Path(str(lp)).name),
                    }
                )
            else:
                extra_attachments.append(att)

        prompt_text = merge_prompt_with_attachments(text, extra_attachments)
        prompt: dict[str, Any] = {"text": prompt_text}
        if v2_files:
            prompt["files"] = v2_files
        tool_meta: dict[str, dict[str, Any]] = {}
        seen_permissions: set[str] = set()
        # Existing history reads and earlier streams both feed this session baseline.
        seen_compactions = self._seen_compactions.setdefault(session_id, set())
        global_forms = self._global_forms.setdefault(session_id, set())
        has_text_emitted = False
        last_seq: int | None = None
        receipt = None
        delivered = False
        seen_text: dict[str, str] = {}
        scoped = {"sessionId": session_id, "runId": run_id, "requestId": request_id}

        # This is a turn event stream, so a silent tool must not hit the request read timeout.
        stream_timeout = httpx.Timeout(180.0, connect=4.0, read=None)
        async with c.stream("GET", f"{self.serve_url}/api/event", timeout=stream_timeout) as stream:
            if stream.status_code != 200:
                if not receipt_protocol and worktree_cwd is None:
                    # Older interactive clients expect the local Accepted/Failed
                    # sequence. No POST is made and no provider receipt is implied.
                    await emit({"type": "Accepted", "provider": self.provider, **scoped})
                self.metrics.inc("upstream_errors")
                await emit({
                    "type": "Failed", "provider": self.provider, "sessionId": session_id,
                    "runId": run_id, "requestId": request_id,
                    "code": "upstream_error",
                    "message": f"opencode v2 事件流不可用（HTTP {stream.status_code}）",
                })
                return
            location = None
            if worktree_cwd is not None:
                details = await self._read_orch_session(c, session_id, worktree_cwd)
                actual_model = details.get("model")
                if pinned_model is not None and (
                    not isinstance(actual_model, dict)
                    or any(actual_model.get(k) != value for k, value in pinned_model.items())
                ):
                    raise OpenCodeOrchModelUnavailable("OpenCode did not retain the requested model")
                location = {"location[directory]": str(worktree_cwd)}
            p_res = await c.post(f"{self.serve_url}/api/session/{session_id}/prompt", params=location,
                                 json=prompt if receipt_protocol else {"prompt": prompt})
            response = self._require_json_or_no_content(p_res)
            if receipt_protocol:
                receipt = self._inbox_receipt(response, session_id)
                if receipt is None:
                    await emit({"type": "Failed", "provider": self.provider, **scoped,
                                "code": "opencode_receipt_unverified",
                                "message": "OpenCode 未返回可核对的接单回执；本次没有重发"})
                    return
            await emit({"type": "Accepted", "provider": self.provider, **scoped})
            async for line in self._v2_event_lines(stream):
                if not line.startswith("data:"):
                    continue
                try:
                    evt = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue
                sync = evt.get("syncEvent")
                if evt.get("type") == "sync" and isinstance(sync, dict) and sync.get("type") in _V2_COMPACTION_ENDED:
                    evt = sync
                etype = str(evt.get("type") or "")
                data = evt.get("data") if isinstance(evt.get("data"), dict) else {}
                if etype in _V2_COMPACTION_ENDED and not data and isinstance(evt.get("properties"), dict):
                    data = evt["properties"]
                form_obj = data.get("form") if isinstance(data.get("form"), dict) else {}
                evt_sid = form_obj.get("sessionID") or data.get("sessionID")
                global_form = evt_sid == "global" and (
                    etype == "form.created" or (etype in ("form.replied", "form.cancelled") and data.get("id") in global_forms)
                )
                if evt_sid and evt_sid != session_id and not global_form:
                    continue
                if receipt_protocol:
                    if evt_sid != session_id and not global_form:
                        continue
                    if etype == "session.inbox.delivered":
                        if data.get("inboxID") == receipt:
                            delivered = True
                        elif delivered:
                            # A second input now shares this execution.
                            # Only an unambiguous persisted receipt may settle it.
                            break
                        continue
                    if not delivered:
                        continue
                    if etype in ("session.execution.succeeded", "session.execution.failed",
                                 "session.execution.interrupted"):
                        # A session-wide terminal has no inbox ID. Use it to
                        # start reading, never to settle an individual prompt.
                        break

                # History sequences belong to the session, even on the global stream.
                if not global_form:
                    for durable in (evt.get("durable"), data.get("durable")):
                        seq = durable.get("seq") if isinstance(durable, dict) else None
                        if type(seq) is int and seq > 0:
                            last_seq = max(last_seq or 0, seq)
                            break

                if etype in _V2_COMPACTION_ENDED and evt_sid == session_id:
                    if boundary := await self._v2_compaction(session_id, data, seen_compactions):
                        await emit({**compaction_frame(boundary), "sessionId": session_id, "runId": run_id})
                elif etype == "session.text.started":
                    if has_text_emitted:
                        await emit({"type": "TextDelta", "sessionId": session_id, "runId": run_id, "text": "\n\n"})
                elif etype == "session.text.delta":
                    delta = data.get("delta")
                    if isinstance(delta, str) and delta:
                        if receipt_protocol:
                            assistant_id = data.get("assistantMessageID")
                            if not isinstance(assistant_id, str) or not assistant_id:
                                continue
                            seen_text[assistant_id] = seen_text.get(assistant_id, "") + delta
                        has_text_emitted = True
                        await emit({"type": "TextDelta", "sessionId": session_id, "runId": run_id, "text": delta})
                elif etype == "session.reasoning.delta":
                    delta = data.get("delta")
                    if isinstance(delta, str) and delta:
                        await emit({"type": "ThoughtDelta", "sessionId": session_id, "runId": run_id, "text": delta})
                elif etype == "session.tool.input.started":
                    call_id = str(data.get("id") or "")
                    name = str(data.get("name") or "tool")
                    if call_id:
                        tool_meta[call_id] = {"name": name, "started": time.monotonic()}
                        await emit(
                            build_tool_call_update(
                                session_id=session_id,
                                run_id=run_id,
                                request_id=request_id,
                                call_id=call_id,
                                name=name,
                                status="running",
                                title=name,
                            )
                        )
                elif etype == "session.tool.called":
                    call_id = str(data.get("id") or "")
                    tmeta = tool_meta.setdefault(call_id, {"name": str(data.get("name") or "tool"), "started": time.monotonic()})
                    name = str(data.get("name") or tmeta.get("name") or "tool")
                    tool_in = data.get("input")
                    title = _summarize_tool_title(name, tool_in)
                    tmeta["title"] = title
                    tmeta["input"] = tool_in
                    sub_sid = None
                    if isinstance(tool_in, dict):
                        sub_sid = str(tool_in.get("session_id") or tool_in.get("sessionID") or "") or None
                    await emit(
                        build_tool_call_update(
                            session_id=session_id,
                            run_id=run_id,
                            request_id=request_id,
                            call_id=call_id,
                            name=name,
                            status="running",
                            title=title,
                            tool_input=tool_in,
                            subagent_session_id=sub_sid,
                        )
                    )
                    if name.lower() in ("todowrite", "todo_write", "todo") and isinstance(tool_in, dict) and isinstance(tool_in.get("todos"), list):
                        await emit(build_todo_updated_event(session_id=session_id, run_id=run_id, request_id=request_id, items=tool_in["todos"]))
                elif etype == "session.tool.progress":
                    call_id = str(data.get("id") or "")
                    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
                    partial = meta.get("output") or meta.get("stdout")
                    sub_sid = str(meta.get("sessionID") or meta.get("childSessionID") or "") or None
                    if call_id and (sub_sid or (isinstance(partial, str) and partial)):
                        tmeta = tool_meta.get(call_id, {})
                        if sub_sid:
                            tmeta["subagentSessionId"] = sub_sid
                        await emit(
                            build_tool_call_update(
                                session_id=session_id,
                                run_id=run_id,
                                request_id=request_id,
                                call_id=call_id,
                                name=str(tmeta.get("name") or "tool"),
                                status="running",
                                title=tmeta.get("title"),
                                delta_output=partial if isinstance(partial, str) else None,
                                subagent_session_id=sub_sid,
                            )
                        )
                elif etype == "session.tool.success":
                    call_id = str(data.get("id") or "")
                    tmeta = tool_meta.pop(call_id, {})
                    started = tmeta.get("started")
                    dur = int((time.monotonic() - started) * 1000) if isinstance(started, (int, float)) else None
                    out_text = _extract_v2_tool_output(data.get("content"))
                    media = _extract_content_media(data.get("content"), tmeta.get("input"))
                    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
                    sub_sid = str(meta.get("sessionID") or meta.get("childSessionID") or tmeta.get("subagentSessionId") or "") or None
                    await emit(
                        build_tool_call_update(
                            session_id=session_id,
                            run_id=run_id,
                            request_id=request_id,
                            call_id=call_id or uuid4().hex,
                            name=str(tmeta.get("name") or "tool"),
                            status="completed",
                            title=tmeta.get("title"),
                            tool_input=tmeta.get("input"),
                            output=out_text,
                            duration_ms=dur,
                            subagent_session_id=sub_sid,
                            media=media or None,
                        )
                    )
                elif etype == "session.tool.failed":
                    call_id = str(data.get("id") or "")
                    tmeta = tool_meta.pop(call_id, {})
                    started = tmeta.get("started")
                    dur = int((time.monotonic() - started) * 1000) if isinstance(started, (int, float)) else None
                    out_text = _extract_v2_tool_output(data.get("content"))
                    err_msg = str(data.get("error") or "Tool execution failed")
                    await emit(
                        build_tool_call_update(
                            session_id=session_id,
                            run_id=run_id,
                            request_id=request_id,
                            call_id=call_id or uuid4().hex,
                            name=str(tmeta.get("name") or "tool"),
                            status="error",
                            title=tmeta.get("title"),
                            tool_input=tmeta.get("input"),
                            output=out_text,
                            error=err_msg,
                            duration_ms=dur,
                        )
                    )
                elif etype == "form.created" and form_obj:
                    form_id = str(form_obj.get("id") or "")
                    if not form_id:
                        continue
                    if global_form:
                        global_forms.add(form_id)
                    await emit(
                        {
                            "type": "FormRequest",
                            "sessionId": session_id,
                            "runId": run_id,
                            "requestId": request_id,
                            "formId": form_id,
                            "title": str(form_obj.get("title") or "需要补充确认信息"),
                            "fields": form_obj.get("fields") or [],
                        }
                    )
                elif etype in ("form.replied", "form.cancelled") and data.get("id"):
                    global_forms.discard(str(data["id"]))
                    await emit(
                        {
                            "type": "FormResolved",
                            "sessionId": session_id,
                            "formId": str(data["id"]),
                            "cancelled": etype == "form.cancelled",
                        }
                    )
                elif etype == "session.step.ended":
                    tokens = data.get("tokens")
                    if isinstance(tokens, dict):
                        counts = extract_usage_counts(tokens)
                        if sum(counts.values()) > 0:
                            sel_model = (options or {}).get("model") or ""
                            ctx_win = self._model_context_windows.get(sel_model)
                            context = self._context_usage(data, sel_model)
                            if context:
                                await emit({"type": "ContextUsage", "sessionId": session_id,
                                            "runId": run_id, "requestId": request_id, "contextUsage": context})
                            await emit(
                                build_token_usage_event(
                                    session_id=session_id,
                                    run_id=run_id,
                                    request_id=request_id,
                                    message_id=str(data.get("assistantMessageID") or "") or None,
                                    scope="turn",
                                    input_tokens=counts["inputTokens"],
                                    cached_input_tokens=counts["cachedInputTokens"],
                                    output_tokens=counts["outputTokens"],
                                    reasoning_tokens=counts["reasoningTokens"],
                                    total_tokens=counts["totalTokens"],
                                    context_window=ctx_win,
                                    model=sel_model or None,
                                    source="exact",
                                )
                            )
                elif etype == "permission.asked":
                    perm_id = str(data.get("id") or "")
                    if perm_id and perm_id not in seen_permissions:
                        seen_permissions.add(perm_id)
                        await self._reply_to_permission(c, "/api", session_id, perm_id, data, request_approval)
                elif etype == "session.renamed" and data.get("title"):
                    await emit({"type": "SessionRenamed", "sessionId": session_id, "title": str(data["title"])})
                elif etype == "session.execution.failed":
                    message, code = _failure_from_error(data.get("error"))
                    await emit({"type": "Failed", "provider": self.provider, "sessionId": session_id, "runId": run_id, "requestId": request_id, "code": code, "message": message})
                    return
                elif etype == "session.execution.interrupted":
                    await emit({"type": "Failed", "provider": self.provider, "sessionId": session_id, "runId": run_id, "requestId": request_id, "code": "cancelled", "message": "已中断当前 OpenCode 任务"})
                    return
                elif etype == "session.execution.succeeded":
                    await emit({"type": "Completed", "sessionId": session_id, "runId": run_id, "requestId": request_id})
                    return

        if receipt is not None:
            terminal = await self._reconcile_v2_receipt(c, session_id=session_id, inbox_id=receipt, location=location)
            if terminal is not None:
                for rid, body in terminal["text"].items():
                    prior = seen_text.get(rid, "")
                    if body.startswith(prior) and (delta := body[len(prior):]):
                        await emit({"type": "TextDelta", "sessionId": session_id, "runId": run_id, "text": delta})
        else:
            terminal = await self._reconcile_v2_terminal(c, session_id=session_id, after=last_seq)
        if terminal is None:
            code, message = (("opencode_receipt_unverified", "无法核对本次 OpenCode 回合的结束回执；没有重发提示")
                             if receipt_protocol else ("stream_closed", "opencode v2 事件流已关闭但未收到完成信号"))
        elif terminal["status"] == "succeeded":
            await emit({"type": "Completed", "sessionId": session_id, "runId": run_id, "requestId": request_id})
            return
        elif terminal["status"] == "interrupted":
            code, message = "cancelled", "已中断当前 OpenCode 任务"
        else:
            message, code = _failure_from_error(terminal.get("error"))
        await emit({"type": "Failed", "provider": self.provider, "sessionId": session_id, "runId": run_id,
                    "requestId": request_id, "code": code, "message": message})

    async def list_agents(self) -> list[dict[str, Any]]:
        async with self._client() as c:
            res = await c.get(f"{self.serve_url}/api/agent")
            if not self._is_json_response(res):
                return []
            raw = res.json() or {}
            rows = raw.get("data", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            out: list[dict[str, Any]] = []
            for r in rows:
                if not isinstance(r, dict) or r.get("hidden"):
                    continue
                aid = str(r.get("id") or r.get("name") or "").strip()
                if not aid:
                    continue
                out.append(
                    {
                        "id": aid,
                        "name": str(r.get("name") or aid),
                        "description": str(r.get("description") or ""),
                        "mode": str(r.get("mode") or "primary"),
                    }
                )
            return out

    async def list_skills(self) -> list[dict[str, Any]]:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            directory = getattr(self, "_default_cwd", None) or (
                self.allowed_roots[0] if self.allowed_roots else None
            )
            directory_key = "location[directory]" if prefix == "/api" else "directory"
            params = {directory_key: str(directory)} if directory else None
            res = await c.get(f"{self.serve_url}{prefix}/skill", params=params)
            data = self._optional_json(res)

        if prefix == "/api":
            data = data.get("data") if isinstance(data, dict) else None
        if not isinstance(data, list):
            return []

        skills: list[dict[str, Any]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name:
                continue
            location = row.get("location")
            skills.append({
                "id": location or name,
                "name": name,
                "title": name,
                "description": row.get("description"),
                "source": "user",
                "path": location,
                "enabled": True,
                "pluginId": None,
                "cwd": "",
            })
        return skills

    async def read_config(self) -> dict[str, Any] | None:
        directory = getattr(self, "_default_cwd", None) or (
            self.allowed_roots[0] if self.allowed_roots else None
        )
        params = {"directory": str(directory)} if directory else None
        async with self._client() as c:
            res = await c.get(f"{self.serve_url}/config", params=params)
            data = self._optional_json(res)
        return data if isinstance(data, dict) else None

    async def list_mcp_servers(self) -> list[dict[str, Any]]:
        async with self._client() as c:
            for path in ("/api/mcp", "/mcp"):
                res = await c.get(f"{self.serve_url}{path}", timeout=6)
                data = self._optional_json(res)
                if data is None:
                    continue
                if isinstance(data, dict) and path == "/api/mcp":
                    data = data.get("data")
                if isinstance(data, dict):
                    return [{"name": k, **(v if isinstance(v, dict) else {"status": str(v)})} for k, v in data.items()]
                if isinstance(data, list):
                    return [item for item in data if isinstance(item, dict)]
            return []

    async def _cancel_v2_form(self, client: httpx.AsyncClient, url: str) -> httpx.Response | None:
        document = self._optional_json(await client.get(f"{self.serve_url}/doc", timeout=2))
        paths = document.get("paths") if isinstance(document, dict) else None
        if not isinstance(paths, dict):
            return await client.delete(url)
        for path, operations in paths.items():
            if isinstance(operations, dict) and "delete" in operations and re.fullmatch(r"/api/session/\{[^/]+\}/form/\{[^/]+\}", path):
                return await client.delete(url)
        for path, operations in paths.items():
            if isinstance(operations, dict) and "post" in operations and re.fullmatch(r"/api/session/\{[^/]+\}/form/\{[^/]+\}/reject", path):
                return await client.post(f"{url}/reject")
        return None

    async def reply_form(
        self,
        *,
        session_id: str,
        form_id: str,
        answer: dict[str, Any] | None = None,
        cancel: bool = False,
    ) -> dict[str, Any]:
        if re.fullmatch(r"[A-Za-z0-9_-]+", form_id) is None:
            raise ValueError("Invalid OpenCode form ID")
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            if self._generation is None:
                return {"supported": False}
            directory = await self._session_directory(c, prefix, session_id)
            if prefix == "/api":
                form_session = "global" if form_id in self._global_forms.get(session_id, ()) else session_id
                url = f"{self.serve_url}/api/session/{form_session}/form/{form_id}"
                if cancel:
                    res = await self._cancel_v2_form(c, url)
                else:
                    res = await c.post(f"{url}/reply", json={"answer": answer or {}})
            else:
                action = "reject" if cancel else "reply"
                res = await c.post(
                    f"{self.serve_url}/question/{form_id}/{action}",
                    params={"directory": str(directory)},
                    json=None if cancel else {"answers": _question_answers(answer or {})},
                )
            if res is None or res.status_code in (404, 405, 501):
                return {"supported": False}
            self._require_json_or_no_content(res)
            return {"sessionId": session_id, "formId": form_id, "cancelled": cancel}

    async def cancel(self, *, session_id: str, run_id: str | None = None) -> None:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            directory = await self._session_directory(c, prefix, session_id)
            if prefix == "/api":
                response = await c.post(f"{self.serve_url}/api/session/{session_id}/interrupt")
            else:
                response = await c.post(f"{self.serve_url}/session/{session_id}/abort", params={"directory": str(directory)})
            self._require_json_or_no_content(response)

    async def rename_session(self, *, session_id: str, title: str) -> dict[str, Any]:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            await self._session_directory(c, prefix, session_id)
            res = await c.patch(f"{self.serve_url}{prefix}/session/{session_id}", json={"title": title})
            self._require_json_or_no_content(res)
        return {"sessionId": session_id, "title": title}

    async def delete_session(self, *, session_id: str) -> None:
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            try:
                await self._session_directory(c, prefix, session_id)
            except _SessionNotFound:
                return
            res = await c.delete(f"{self.serve_url}{prefix}/session/{session_id}")
            if res.status_code != 404:
                self._require_json_or_no_content(res)
            self._seen_compactions.pop(session_id, None)

    async def _v2_compaction(
        self, session_id: str, data: dict[str, Any], seen: set[str],
    ) -> dict[str, Any] | None:
        if message_id := data.get("messageID"):
            boundary = _opencode_compaction({
                "type": "compaction", "id": message_id, "summary": data.get("text"),
                "time": {"created": data.get("timestamp")},
            })
            if boundary and boundary["id"] not in seen:
                seen.add(boundary["id"])
                return boundary
            return None
        return await self._latest_compaction(session_id, seen)

    async def _latest_compaction(self, session_id: str, seen: set[str]) -> dict[str, Any] | None:
        try:
            items = await self._history_items(session_id, limit=8, exact_limit=True)
        except httpx.TransportError:
            return None
        boundaries = [boundary for item in items if (boundary := _opencode_compaction(item))]
        latest = next((row for row in reversed(boundaries) if row["id"] not in seen), None)
        seen.update(row["id"] for row in boundaries)
        return latest

    async def compact_session(self, *, session_id: str) -> dict[str, Any]:
        seen = self._seen_compactions.setdefault(session_id, set())
        async with self._client() as c:
            prefix = await self._detect_api_prefix(c)
            directory = await self._session_directory(c, prefix, session_id)
            if prefix == "/api":
                res = await c.post(f"{self.serve_url}/api/session/{session_id}/compact", json={})
            else:
                location = {"directory": str(directory)}
                history = self._optional_json(await c.get(f"{self.serve_url}/session/{session_id}/message", params={**location, "limit": 8}))
                seen.update(boundary["id"] for row in history or [] if isinstance(row, dict)
                            and (boundary := _opencode_compaction(row)))
                models = [row["info"].get("model") or row["info"] for row in history or []
                          if isinstance(row, dict) and isinstance(row.get("info"), dict)]
                body = next(({"providerID": model["providerID"], "modelID": model["modelID"]}
                             for model in models if isinstance(model, dict) and model.get("providerID") and model.get("modelID")), {})
                res = await c.post(f"{self.serve_url}/session/{session_id}/summarize", params=location, json=body)
            if not res.is_success:
                return {"supported": False, "message": "OpenCode 未接受上下文压缩请求"}
            self._require_json_or_no_content(res)
        if boundary := await self._latest_compaction(session_id, seen):
            return compaction_frame(boundary)
        return {"supported": True, "compactionPending": True, "message": "已提交 OpenCode 压缩请求，等待代理报告结果"}
