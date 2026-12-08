"""Accept orchestration dispatches and report terminal turns.

Isolated dispatches persist reservation, checkout, and delivery-claim receipts.
Legacy shared dispatches retain the older in-memory lifetime.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from .config import NodeConfig
from .orch_receipts import DispatchJournal
from .session_events import EventStore, MAX_SESSION_SEQ, PromptEvents
from .worktree import ORCH_SHA, OrchCheckout, create_orch_worktree, project_identity


_LOG = logging.getLogger(__name__)
_PROVIDERS = frozenset({"codex", "opencode", "hermes", "antigravity", "openclaw"})
_BUSY = {"ok": False, "code": "busy", "error": "Session is busy"}
StartPrompt = Callable[[Any, str], Awaitable[None]]
_PreparePrompt = Callable[..., Awaitable[tuple[str, StartPrompt]]]
WORKTREE_V1 = "orch.worktree.v1"
DISPATCH_V2 = "orch.dispatch.v2"
_OPENCODE_MODEL_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.:+/-]{1,160}")


@dataclass
class _Dispatch:
    session_id: str
    run_id: str
    task_id: str
    provider: str
    start: StartPrompt | None
    journal_scope: str | None = None
    receipt: dict | None = None
    delivery_fence: int | None = None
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
        journal_path: Path, supports_worktree: Callable[[str], bool],
    ) -> None:
        self._config = config
        self._send_prompt = send_prompt
        self._session_busy = session_busy
        self._core_url = core_url.rstrip("/")
        self._node_token = node_token
        self._transport = transport
        self._journal = DispatchJournal(journal_path)
        self._supports_worktree = supports_worktree
        self._worktree_preparing: dict[str, tuple[str, asyncio.Task[dict]]] = {}
        self._dispatches: dict[str, _Dispatch] = {}
        self._preparing: dict[str, asyncio.Future[dict]] = {}
        self._reports: set[asyncio.Task[None]] = set()

    async def handle(self, frame: dict, *, node_id: str | None = None) -> dict:
        if not self._config.orch_dispatch_enabled:
            return {"ok": False, "code": "disabled"}

        dispatch_id = frame.get("dispatchId")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            return {"ok": False, "code": "rejected", "error": "Invalid dispatch ID"}
        isolation = frame.get("isolation", "shared")
        operation_id, fence = frame.get("operationId"), frame.get("deliveryFence")
        v2 = operation_id is not None or fence is not None
        if v2 and (isolation != "worktree" or operation_id != dispatch_id
                   or type(fence) is not int or not 0 < fence <= 2**31 - 1):
            return {"ok": False, "code": "unsupported_dispatch_protocol"}
        if isolation == "worktree":
            ready = await self._handle_worktree(frame, dispatch_id, node_id)
            state = ready.get("_node_state", "prepared")
            clean = {key: value for key, value in ready.items() if key != "_node_state"}
            if v2 and clean["ok"]:
                clean.update(operationId=dispatch_id, deliveryFence=fence, nodeState=state)
            return clean
        if isolation != "shared" or frame.get("baseSha") is not None or frame.get("model") is not None:
            return {"ok": False, "code": "unsupported_isolation"}
        if dispatch := self._dispatches.get(dispatch_id):
            if dispatch.journal_scope is not None:
                return {"ok": False, "code": "dispatch_conflict"}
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

    async def _handle_worktree(self, frame: dict, dispatch_id: str, node_id: str | None) -> dict:
        try:
            if str(UUID(dispatch_id)) != dispatch_id:
                raise ValueError()
        except ValueError:
            return {"ok": False, "code": "rejected"}
        provider, cwd, base = (frame.get(key) for key in ("provider", "cwd", "baseSha"))
        run_id, task_id, prompt = (frame.get(key) for key in ("runId", "taskId", "prompt"))
        if not isinstance(cwd, str) or not cwd.strip():
            return {"ok": False, "code": "worktree_required_cwd"}
        if (not all(isinstance(value, str) and value for value in (run_id, task_id, prompt))
                or frame.get("sessionId") is not None or (base is not None and (
                    not isinstance(base, str) or not ORCH_SHA.fullmatch(base)
                ))):
            return {"ok": False, "code": "worktree_prepare_failed"}
        if not isinstance(provider, str) or not self._supports_worktree(provider):
            return {"ok": False, "code": "isolation_unsupported"}
        model = frame.get("model")
        if model is not None and (
            provider != "opencode" or not isinstance(model, str) or not _OPENCODE_MODEL_ID.fullmatch(model)
        ):
            return {"ok": False, "code": "invalid_isolated_model"}
        binding_names = ("devWorkspaceId", "workspaceGeneration", "checkoutId", "workspaceRepoKey")
        binding = {key: frame.get(key) for key in binding_names} if any(key in frame for key in binding_names) else {}
        if binding:
            repo_key = binding["workspaceRepoKey"]
            generation = binding["workspaceGeneration"]
            try:
                uuid_keys = ("devWorkspaceId", "checkoutId")
                if any(str(UUID(binding[k])) != binding[k] for k in uuid_keys):
                    raise ValueError()
            except (TypeError, ValueError, AttributeError):
                return {"ok": False, "code": "workspace_binding_invalid"}
            if (frame.get("operationId") is None or base is None
                    or type(generation) is not int or generation < 1 or generation > 2**31 - 1
                    or not isinstance(repo_key, str) or not re.fullmatch(r"git:[0-9a-f]{64}", repo_key)):
                return {"ok": False, "code": "workspace_binding_invalid"}
        scope = self._scope(node_id)
        identity = (scope, provider, run_id, task_id, frame.get("attempt"), prompt, cwd, base)
        # Don't invalidate existing journal entries for unspecified selections.
        if model is not None:
            identity += (model,)
        # Delivery fences can change; the durable command identity must not.
        # Plain V1 cannot bypass a previously recorded V2 authorization.
        if frame.get("operationId") is not None:
            identity += (DISPATCH_V2,)
        if binding:
            identity += tuple(binding.values())
        fingerprint = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        if pending := self._worktree_preparing.get(dispatch_id):
            if pending[0] != fingerprint:
                return {"ok": False, "code": "dispatch_conflict"}
            return await asyncio.shield(pending[1])
        task_key = frame.get("taskKey") or task_id
        title = f"[orch:{run_id[:8]}/{task_key}] {frame.get('taskTitle') or ''}".strip()[:120]
        fields = {"title": title, "dispatchId": dispatch_id, "runId": run_id, "taskKey": task_key}

        async def prepare() -> dict:
            try:
                phase, receipt = await asyncio.to_thread(self._journal.reserve, scope, dispatch_id, fingerprint)
                if phase == "conflict":
                    return {"ok": False, "code": "dispatch_conflict"}
                if phase == "preparing":
                    return {"ok": False, "code": "dispatch_preparing"}
                if phase == "claimed" and receipt:
                    return {**receipt, "_node_state": "delivery_claimed"}
                if phase == "failed":
                    return {"ok": False, "code": "worktree_prepare_failed"}
                if phase == "ready" and receipt and dispatch_id in self._dispatches:
                    return receipt
                if phase != "new":
                    # Node restarted before claiming a prepared session. Its
                    # upstream state cannot be reconstructed reliably here.
                    return {"ok": False, "code": "dispatch_recovery_required"}

                def record_plan(checkout: OrchCheckout) -> None:
                    if not self._journal.update(scope, dispatch_id, "preparing", "preparing", checkout.receipt()):
                        raise RuntimeError("Lost worktree reservation")

                try:
                    if binding:
                        observed = await asyncio.to_thread(project_identity, Path(cwd), self._config.allowed_roots)
                        if observed.get("projectKey") != binding["workspaceRepoKey"]:
                            await asyncio.to_thread(self._journal.update, scope, dispatch_id, "preparing", "failed")
                            return {"ok": False, "code": "workspace_repo_mismatch"}
                    checkout = await asyncio.to_thread(
                        create_orch_worktree, cwd, dispatch_id, scope, base, self._config.allowed_roots,
                        on_plan=record_plan,
                    )
                    sid, start = await self._send_prompt(
                        provider, None, prompt, str(checkout.cwd), fields, checkout=checkout,
                        **({"model": model} if model is not None else {}),
                    )
                    if self._busy(provider, sid):
                        raise RuntimeError("Provider returned an already busy session")
                except Exception:
                    fail = {"ok": False, "code": "worktree_prepare_failed"}
                    # A path may already exist; don't delete it or silently reset it.
                    await asyncio.to_thread(self._journal.update, scope, dispatch_id, "preparing", "failed")
                    return fail
                response = {"ok": True, "sessionId": sid, **checkout.receipt(), **binding}
                if not await asyncio.to_thread(
                    self._journal.update, scope, dispatch_id, "preparing", "ready", response,
                ):
                    return {"ok": False, "code": "dispatch_recovery_required"}
                self._dispatches[dispatch_id] = _Dispatch(
                    sid, run_id, task_id, provider, start, journal_scope=scope, receipt=response,
                )
                return response
            except (OSError, sqlite3.Error, ValueError):
                _LOG.warning("Could not persist isolated orchestration dispatch")
                return {"ok": False, "code": "dispatch_recovery_required"}
            finally:
                self._worktree_preparing.pop(dispatch_id, None)

        task = asyncio.create_task(prepare())
        self._worktree_preparing[dispatch_id] = (fingerprint, task)
        # A websocket disconnect cancels callers, not the durable preparation.
        return await asyncio.shield(task)

    def _scope(self, node_id: str | None) -> str:
        return sha256(f"{self._core_url}\n{node_id or self._node_token}".encode()).hexdigest()

    def registered_receipt(self, binding: dict[str, Any], node_id: str) -> dict | None:
        fields = ("operationId", "checkoutId", "devWorkspaceId", "workspaceGeneration",
                  "workspaceRepoKey", "worktreeId", "provider", "sessionId")
        generation = binding["workspaceGeneration"]
        if (type(generation) is not int or not 0 < generation <= 2_147_483_647
                or any(not isinstance(binding[key], str) or not 1 <= len(binding[key]) <= 255
                       for key in fields if key != "workspaceGeneration")
                or binding["provider"] not in _PROVIDERS):
            return None
        recorded = self._journal.read(self._scope(node_id), binding["operationId"])
        if recorded is None:
            return None
        phase, receipt = recorded
        return receipt if phase == "claimed" and all(
            receipt.get(key) == binding[key] for key in fields if key not in ("operationId", "provider")
        ) else None

    def is_registered_session(self, node_id: str, session_id: str) -> bool:
        return self._journal.has_registered_session(self._scope(node_id), session_id)

    def read_workspace_session(self, frame: dict[str, Any], node_id: str, log_path: Path) -> dict:
        fields = ("operationId", "checkoutId", "devWorkspaceId", "workspaceGeneration",
                  "workspaceRepoKey", "worktreeId", "provider", "sessionId")
        binding = {key: frame.get(key) for key in fields}
        if self.registered_receipt(binding, node_id) is None:
            return {"ok": False, "code": "workspace_session_not_recorded"}
        op = binding["operationId"]
        # Match the exact operation in the persisted event log as well as the
        # Node's Git checkout receipt; a reused provider ID alone is insufficient.
        with EventStore(log_path, read_only=True) as store:
            result = store.orch_session_excerpt(binding["sessionId"], binding["provider"], op)
        if result is None:
            return {"ok": False, "code": "workspace_session_not_recorded"}
        epoch, snapshot = result
        return {
            "ok": True, "binding": binding, "epoch": epoch, "lastSeq": snapshot.lastSeq,
            "messages": [{"role": item["role"], "text": item["text"][:4000]}
                         for item in snapshot.messages[-40:]
                         if item.get("role") in ("user", "assistant", "system")
                         and isinstance(item.get("text"), str) and item["text"]],
        }

    async def authorize_fenced_start(self, dispatch_id: str, fence: int) -> StartPrompt | None:
        dispatch = self._dispatches.get(dispatch_id)
        if dispatch is None or dispatch.start is None or dispatch.journal_scope is None:
            return None
        try:
            async with httpx.AsyncClient(trust_env=False, transport=self._transport, timeout=25.0) as client:
                url = f"{self._core_url}/api/v1/orch/dispatches/{quote(dispatch_id, safe='')}/start"
                for delay in (0, .08, .24, .7, 1.4, 2.8, 3, 3, 3, 3):
                    await asyncio.sleep(delay)
                    response = await client.post(
                        url, headers={"Authorization": f"Bearer {self._node_token}"},
                        json={"sessionId": dispatch.session_id, "operationId": dispatch_id, "deliveryFence": fence},
                    )
                    response.raise_for_status()
                    result = response.json()
                    if result.get("pending") is True:
                        continue
                    if result.get("started") is not True:
                        return None
                    if not await asyncio.to_thread(
                        self._journal.update, dispatch.journal_scope, dispatch_id, "ready", "claimed",
                    ):
                        return None
                    dispatch.delivery_fence = fence
                    return self.take_prompt(dispatch_id)
        except (OSError, sqlite3.Error, ValueError, httpx.HTTPError):
            _LOG.warning("Could not confirm a fenced orchestration start")
        # If a grant response was lost, Core still owns the durable claimed
        # state. A subsequent start request cannot grant it a second time.
        return None

    async def authorize_start(self, dispatch_id: str) -> bool:
        dispatch = self._dispatches.get(dispatch_id)
        if dispatch is None:
            return False
        if dispatch.journal_scope is None:
            return True
        authorized = False
        try:
            if not await asyncio.to_thread(
                self._journal.update, dispatch.journal_scope, dispatch_id, "ready", "claimed", dispatch.receipt,
            ):
                return False
            # Never send a prompt before Core has committed and claimed the
            # exact matching receipt. A lost response cannot start two turns.
            async with httpx.AsyncClient(trust_env=False, transport=self._transport, timeout=30.0) as client:
                url = f"{self._core_url}/api/v1/orch/dispatches/{quote(dispatch_id, safe='')}/start"
                for delay in (0.0, 0.08, 0.24, 0.7, 1.4):
                    await asyncio.sleep(delay)
                    response = await client.post(
                        url, headers={"Authorization": f"Bearer {self._node_token}"},
                        json={"sessionId": dispatch.session_id},
                    )
                    if response.status_code != 404:
                        response.raise_for_status()
                        authorized = response.json().get("started") is True
                        return authorized
        except (OSError, sqlite3.Error, ValueError, httpx.HTTPError):
            _LOG.warning("Could not claim isolated orchestration dispatch on Core")
        finally:
            if not authorized:
                self._dispatches.pop(dispatch_id, None)
        return False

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
            if dispatch.delivery_fence is not None:
                report.update(operationId=dispatch_id, deliveryFence=dispatch.delivery_fence)
                if dispatch.journal_scope is not None:
                    await asyncio.to_thread(self._journal.save_report, dispatch.journal_scope, dispatch_id, report)
            await self._send_report(dispatch_id, report)
            if dispatch.delivery_fence is not None and dispatch.journal_scope is not None:
                await asyncio.to_thread(self._journal.clear_report, dispatch.journal_scope, dispatch_id)
        except Exception:
            _LOG.warning("Could not report orchestration turn to Core")
        else:
            self._dispatches.pop(dispatch_id, None)

    async def _send_report(self, dispatch_id: str, report: dict[str, Any]) -> None:
        async with httpx.AsyncClient(trust_env=False, transport=self._transport, timeout=30.0) as client:
            response = await client.post(
                f"{self._core_url}/api/v1/orch/dispatches/{quote(dispatch_id, safe='')}/report",
                headers={"Authorization": f"Bearer {self._node_token}"}, json=report,
            )
            response.raise_for_status()

    async def reconcile_reports(self, node_id: str | None) -> None:
        scope = self._scope(node_id)
        try:
            pending = await asyncio.to_thread(self._journal.pending_reports, scope)
        except (OSError, sqlite3.Error, ValueError):
            _LOG.warning("Could not read fenced terminal orchestration receipts")
            return
        for dispatch_id, report in pending:
            try:
                await self._send_report(dispatch_id, report)
                await asyncio.to_thread(self._journal.clear_report, scope, dispatch_id)
                self._dispatches.pop(dispatch_id, None)
            except (OSError, sqlite3.Error, ValueError, httpx.HTTPError):
                _LOG.warning("Could not reconcile a fenced terminal orchestration receipt")
