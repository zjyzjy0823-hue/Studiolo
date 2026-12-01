"""Accept orchestration dispatches and report terminal turns.

Dispatch mappings are memory-only. A node restart loses them, and Core can
reclaim and redispatch the work when the lease expires.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote

import httpx

from .config import NodeConfig
from .session_events import EventStore, MAX_SESSION_SEQ, PromptEvents


_LOG = logging.getLogger(__name__)
_PROVIDERS = frozenset({"codex", "opencode", "hermes", "antigravity", "openclaw"})
_BUSY = {"ok": False, "code": "busy", "error": "Session is busy"}
StartPrompt = Callable[[Any, str], Awaitable[None]]
_PreparePrompt = Callable[[str, str | None, str, str | None, dict[str, str]], Awaitable[tuple[str, StartPrompt]]]


@dataclass
class _Dispatch:
    session_id: str
    run_id: str
    task_id: str
    provider: str
    start: StartPrompt | None
    reporting: bool = False
    last_text: str = ""
    pending_text: str = ""


def _read_turn(
    store_path: Path, provider: str, session_id: str, turn_id: str,
) -> tuple[dict[str, Any], str]:
    # An independent reader avoids taking the live event writer's lock.
    with EventStore(store_path, read_only=True) as store:
        epoch = store.current_epoch()
        if epoch is None:
            return {}, ""
        events = store.events_since(session_id, epoch, 0, limit=MAX_SESSION_SEQ)
    completed = pending = ""
    for event in events:
        if event["turnId"] != turn_id or event["participantId"] != provider:
            continue
        kind, payload = event["type"], event["payload"]
        if kind == "message.assistant.delta":
            pending = (pending + payload["text"][:200])[:200]
        elif kind == "message.assistant.completed":
            completed, pending = payload["text"][:200], ""
        elif kind == "turn.ended":
            return payload, pending or completed
    return {}, pending or completed


class OrchDispatcher:
    def __init__(
        self, *, config: NodeConfig, send_prompt: _PreparePrompt,
        session_busy: Callable[[tuple[str, str]], bool], core_url: str, node_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._send_prompt = send_prompt
        self._session_busy = session_busy
        self._core_url = core_url.rstrip("/")
        self._node_token = node_token
        self._transport = transport
        self._dispatches: dict[str, _Dispatch] = {}
        self._preparing: dict[str, asyncio.Future[dict]] = {}
        self._reports: set[asyncio.Task[None]] = set()

    async def handle(self, frame: dict) -> dict:
        if not self._config.orch_dispatch_enabled:
            return {"ok": False, "code": "disabled"}

        dispatch_id = frame.get("dispatchId")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            return {"ok": False, "code": "rejected", "error": "Invalid dispatch ID"}
        if dispatch := self._dispatches.get(dispatch_id):
            return {"ok": True, "sessionId": dispatch.session_id}
        if preparing := self._preparing.get(dispatch_id):
            return await asyncio.shield(preparing)

        provider = frame.get("provider")
        if not isinstance(provider, str) or provider not in _PROVIDERS:
            return {"ok": False, "code": "unsupported_provider", "error": "Unsupported provider"}
        session_id = frame.get("sessionId")
        if session_id is not None and (
            not isinstance(session_id, str) or (session_id and not session_id.strip()) or len(session_id) > 255
        ):
            return {"ok": False, "code": "rejected", "error": "Invalid session ID"}
        if self._busy(provider, session_id or ""):
            return dict(_BUSY)
        prompt, cwd = frame.get("prompt"), frame.get("cwd")
        run_id, task_id = frame.get("runId"), frame.get("taskId")
        if (not isinstance(prompt, str) or (cwd is not None and not isinstance(cwd, str))
                or not all(isinstance(value, str) and value for value in (run_id, task_id))):
            return {"ok": False, "code": "rejected", "error": "Invalid dispatch fields"}

        task_key = frame.get("taskKey")
        if not isinstance(task_key, str) or not task_key.strip():
            task_key = task_id
        task_title = frame.get("taskTitle")
        title = f"[orch:{run_id[:8]}/{task_key}]"
        if isinstance(task_title, str) and task_title:
            title = f"{title} {task_title}"
        session_fields = {"title": title[:120], "dispatchId": dispatch_id, "runId": run_id, "taskKey": task_key}

        preparing = self._preparing[dispatch_id] = asyncio.get_running_loop().create_future()
        try:
            try:
                sid, start = await self._send_prompt(provider, session_id, prompt, cwd, session_fields)
            except Exception:
                result = {"ok": False, "code": "rejected", "error": "Could not prepare session"}
            else:
                if self._busy(provider, sid):
                    result = dict(_BUSY)
                else:
                    self._dispatches[dispatch_id] = _Dispatch(sid, run_id, task_id, provider, start)
                    result = {"ok": True, "sessionId": sid}
            preparing.set_result(result)
            return result
        finally:
            self._preparing.pop(dispatch_id)
            if not preparing.done():
                preparing.cancel()

    def _busy(self, provider: str, session_id: str) -> bool:
        return self._session_busy((provider, session_id)) or any(
            dispatch.provider == provider and dispatch.session_id == session_id and not dispatch.reporting
            for dispatch in self._dispatches.values()
        )

    def take_prompt(self, dispatch_id: str) -> StartPrompt | None:
        """Claim the prepared prompt after the RPC reply has been sent."""
        dispatch = self._dispatches.get(dispatch_id)
        if dispatch is None:
            return None
        start, dispatch.start = dispatch.start, None
        return start

    def _running_dispatch(self, frame: dict[str, Any]) -> tuple[str, _Dispatch] | None:
        dispatch_id = frame.get("requestId")
        if not isinstance(dispatch_id, str):
            return None
        dispatch = self._dispatches.get(dispatch_id)
        if (dispatch is not None and dispatch.start is None and not dispatch.reporting
                and dispatch.provider == frame.get("provider") and dispatch.session_id == frame.get("sessionId")):
            return dispatch_id, dispatch
        return None

    def observe_unrecorded(self, frame: dict[str, Any]) -> None:
        """Keep a bounded summary when the operator has disabled the session log."""
        matched = self._running_dispatch(frame)
        if matched is None:
            return
        _, dispatch = matched
        kind, text = frame.get("type"), frame.get("text")
        if isinstance(text, str):
            if kind == "TextDelta":
                dispatch.pending_text = (dispatch.pending_text + text[:200])[:200]
            elif kind in ("TextCompleted", "Completed", "Failed"):
                dispatch.last_text, dispatch.pending_text = text[:200], ""
        if kind in ("Completed", "Failed"):
            self.turn_ended(frame, None, None)

    def turn_ended(
        self, frame: dict[str, Any], prompt: PromptEvents | None, store_path: Path | None,
    ) -> None:
        matched = self._running_dispatch(frame)
        if matched is None:
            return
        dispatch_id, dispatch = matched
        turn_id = frame.get("runId") or frame.get("turnId") or (prompt.turn_id if prompt is not None else dispatch_id)
        dispatch.reporting = True
        task = asyncio.create_task(self._report(dispatch_id, dispatch, frame, turn_id, store_path))
        self._reports.add(task)
        task.add_done_callback(self._reports.discard)

    async def finish_reports(self) -> None:
        await asyncio.gather(*self._reports)

    async def _report(
        self, dispatch_id: str, dispatch: _Dispatch, frame: dict[str, Any], turn_id: str, store_path: Path | None,
    ) -> None:
        try:
            ended, summary = {}, dispatch.pending_text or dispatch.last_text
            if store_path is not None:
                with suppress(OSError, sqlite3.Error, ValueError):
                    ended, summary = await asyncio.to_thread(
                        _read_turn, store_path, dispatch.provider, dispatch.session_id, turn_id,
                    )
            status = ended.get("status", "completed" if frame["type"] == "Completed" else "failed")
            usage = ended.get("usage", {})
            token_counts = (
                {key: usage[key] for key in ("in", "out")}
                if all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("in", "out"))
                else None
            )
            code = frame.get("code")
            report = {
                "state": "succeeded" if status == "completed" else "failed",
                "sessionId": dispatch.session_id,
                "turnId": frame.get("turnId") or turn_id,
                "summary": summary,
                "errorCode": code[:64] if status != "completed" and isinstance(code, str) else None,
                "usage": token_counts,
            }
            async with httpx.AsyncClient(trust_env=False, transport=self._transport, timeout=30.0) as client:
                response = await client.post(
                    f"{self._core_url}/api/v1/orch/dispatches/{quote(dispatch_id, safe='')}/report",
                    headers={"Authorization": f"Bearer {self._node_token}"},
                    json=report,
                )
                response.raise_for_status()
        except Exception:
            _LOG.warning("Could not report orchestration turn to Core")
        else:
            self._dispatches.pop(dispatch_id, None)
