"""Upload finished session turns from the node's durable event log."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from itertools import chain
import json
import logging
from typing import Any, TypeVar

import httpx

from .session_events import EventStore, MAX_SESSION_SEQ, SessionEvent


_LOG = logging.getLogger(__name__)
_BATCH_LIMIT = 200
_RECORD_LISTS = ("turns", "messages", "toolCalls")
_T = TypeVar("_T")


@dataclass
class _Batch:
    body: bytes
    finished_seq: int
    partial_rows: int
    finished_turns: int


def _event_time(event: SessionEvent, field: str) -> int:
    value = event["payload"].get(field)
    return value if type(value) is int else event["at"]


def _turn_rows(events: list[SessionEvent], end: SessionEvent) -> Iterator[tuple[str, dict[str, Any]]]:
    turn_id = end["turnId"]
    start = next((event for event in events if event["type"] == "turn.started"), end)
    yield "turns", {
        "turnId": turn_id, "status": "completed", "source": start["payload"].get("source") or "prompt",
        "startedAt": _event_time(start, "startedAt"), "endedAt": _event_time(end, "endedAt"),
        "usage": end["payload"].get("usage", {}), "nodeSeq": end["seq"],
    }

    user_index = 0
    fragments: dict[str, list[str]] = {"message.assistant": [], "thought": []}
    completed_text: dict[str, str] = {}
    assistant_seq = 0
    attachments = None
    started_calls: dict[str, dict[str, Any]] = {}
    for event in events:
        kind, payload, seq = event["type"], event["payload"], event["seq"]
        if kind == "message.user":
            row = {
                "turnId": turn_id, "messageKey": f"{turn_id}:user:{user_index}",
                "role": "user", "text": payload["text"], "nodeSeq": seq,
            }
            if "attachments" in payload:
                row["attachments"] = payload["attachments"]
            yield "messages", row
            user_index += 1
        elif kind.startswith(("message.assistant.", "thought.")):
            field, phase = kind.rsplit(".", 1)
            if phase == "delta":
                fragments[field].append(payload["text"])
            else:
                completed_text[field] = payload.get("text", "")
                if field == "message.assistant":
                    attachments = payload.get("attachments", attachments)
            assistant_seq = seq
        elif kind == "tool.call.started":
            started_calls[payload["callId"]] = payload
        elif kind == "tool.call.completed" and (call_id := payload["callId"]) in started_calls:
            call = started_calls[call_id]
            output = payload.get("output")
            if output is not None and not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            yield "toolCalls", {
                "turnId": turn_id, "callId": call_id, "name": payload.get("name") or call.get("name") or "tool",
                "status": "completed" if payload.get("ok") else "error",
                "input": payload.get("input", call.get("input")),
                "outputPreview": output, "durationMs": payload.get("durationMs"), "nodeSeq": seq,
            }

    if assistant_seq:
        row = {
            "turnId": turn_id, "messageKey": f"{turn_id}:assistant:0", "role": "assistant",
            "text": "".join(fragments["message.assistant"]) or completed_text.get("message.assistant", ""),
            "thought": "".join(fragments["thought"]) or completed_text.get("thought", ""),
            "isPartial": False, "nodeSeq": assistant_seq,
        }
        if attachments is not None:
            row["attachments"] = attachments
        yield "messages", row


def _encode(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _read_ack(response: httpx.Response) -> int:
    response.raise_for_status()
    acked_seq = response.json()["ackedSeq"]
    if type(acked_seq) is not int or not 0 <= acked_seq <= MAX_SESSION_SEQ:
        raise ValueError("Invalid Core ingest acknowledgment")
    return acked_seq


def _build_batches(
    store: EventStore, session_id: str, epoch: str, *, cursor: tuple[int, int] | None = None,
) -> list[_Batch]:
    finished_seq, partial_rows = cursor if cursor is not None else store.core_upload_cursor(session_id, epoch)
    events = store.events_since(session_id, epoch, finished_seq, limit=MAX_SESSION_SEQ)
    first_completions = store.core_upload_turn_ends(session_id, epoch) if cursor is not None else None
    ends: dict[str, SessionEvent] = {}
    skipped_before: dict[str, int] = {}
    skipped_seq = 0
    for event in events:
        turn_id = event["turnId"]
        if (event["type"] == "turn.ended" and turn_id is not None
                and event["payload"].get("status") == "completed"):
            if first_completions is None:
                ends.setdefault(turn_id, event)
            elif event["seq"] in first_completions:
                ends[turn_id] = event
                skipped_before[turn_id] = skipped_seq
            else:
                skipped_seq = event["seq"]
    if not ends:
        return []
    if skipped_before.get(next(iter(ends)), 0):
        # A daemon cursor may have stopped inside a repeated completion.
        partial_rows = 0

    # A turn may have started before another turn was acknowledged. Recover its
    # earlier events so that its text and per-role message indexes stay stable.
    prefix = store.core_upload_turn_prefix(session_id, epoch, finished_seq, list(ends))
    turns: dict[str, list[SessionEvent]] = {turn_id: [] for turn_id in ends}
    for event in chain(prefix, events):
        turn_id = event["turnId"]
        if turn_id in ends and event["seq"] <= ends[turn_id]["seq"]:
            turns[turn_id].append(event)

    header = {
        "externalSessionId": session_id, "headEpoch": epoch,
        "provider": next(iter(ends.values()))["participantId"],
        **store.core_upload_metadata(session_id, epoch),
    }
    batches = []
    records: dict[str, list[dict[str, Any]]] = {name: [] for name in _RECORD_LISTS}
    last_turn_at = None
    finished_turns = 0

    def pack(offset: int) -> None:
        nonlocal last_turn_at, finished_turns
        session = {**header, "headNodeSeq": finished_seq, "lastTurnAt": last_turn_at}
        batches.append(_Batch(_encode({"session": session, **records}), finished_seq, offset, finished_turns))
        for rows in records.values():
            rows.clear()
        last_turn_at = None
        finished_turns = 0

    for turn_id, end in ends.items():
        # Keep a saved row offset associated with the next eligible turn on restart.
        finished_seq = max(finished_seq, skipped_before.get(turn_id, 0))
        ended_at = _event_time(end, "endedAt")
        for index, (name, row) in enumerate(_turn_rows(turns[turn_id], end)):
            if index < partial_rows:
                continue
            if len(records[name]) == _BATCH_LIMIT:
                pack(index)
            records[name].append(row)
            last_turn_at = ended_at if last_turn_at is None else max(last_turn_at, ended_at)
        finished_seq = end["seq"]
        partial_rows = 0
        finished_turns += 1

    if any(records.values()):
        pack(0)
    return batches


async def _run_in_thread(function: Callable[..., _T], *args: Any) -> _T:
    # A canceled uploader must finish outstanding SQLite work before its store closes.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class CoreIngestUploader:
    def __init__(
        self, store: EventStore, core_url: str, node_token: str, *, enabled: bool = True,
        interval: float = 30, transport: httpx.AsyncBaseTransport | None = None,
        before_batch: Callable[[], Awaitable[None]] | None = None,
        on_batch_uploaded: Callable[[str, int], None] | None = None,
        background_guard=None,
    ) -> None:
        self._store = store
        self._url = core_url.rstrip("/") + "/api/v1/fleet/ingest/batch"
        self._token = node_token
        self._enabled = enabled
        self._interval = interval
        self._transport = transport
        self._background_guard = background_guard or (lambda: nullcontext(True))
        self._before_batch = before_batch
        self._on_batch_uploaded = on_batch_uploaded
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._retries: dict[str, tuple[int, float]] = {}
        self._just_deleted: set[str] = set()

    async def start(self) -> None:
        if self._enabled and self._task is None:
            self._wake.set()
            self._task = asyncio.create_task(self._run(), name="core-ingest")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def notify(self, session_id: str) -> None:
        if self._enabled:
            self._wake.set()

    async def queue_deletion(self, session_id: str, provider: str) -> None:
        if not self._enabled:
            return
        await _run_in_thread(self._store.queue_core_upload_deletion, session_id, provider)
        self._just_deleted.add(session_id)
        self.notify(session_id)

    def _scan(self) -> list[str]:
        return self._store.core_upload_sessions(self._store.epoch())

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            deadlines = [deadline for _, deadline in self._retries.values()]
            timeout = min(self._interval, max(0, min(deadlines) - loop.time())) if deadlines else self._interval
            # wait_for(..., 0) cancels even an already-set asyncio.Event.
            if timeout > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            self._wake.clear()
            with self._background_guard() as admitted:
                if not admitted:
                    # No lost notifications or tight retry spin while fenced.
                    self._wake.set()
                    await asyncio.sleep(1)
                    continue
                await self._upload_cycle(loop)

    async def _upload_cycle(self, loop) -> None:
        try:
            sessions = await _run_in_thread(self._scan)
        except Exception:
            _LOG.error("Could not scan Core ingest queue")
            await asyncio.sleep(min(self._interval, 1))
            return
        session_ids = set(sessions)
        self._retries = {sid: retry for sid, retry in self._retries.items() if sid in session_ids}
        self._just_deleted.intersection_update(session_ids)
        for session_id in sessions:
            if session_id in self._just_deleted or self._retries.get(session_id, (0, 0))[1] <= loop.time():
                self._just_deleted.discard(session_id)
                await self.upload_session(session_id)

    async def upload_session(self, session_id: str, epoch: str | None = None) -> None:
        if not self._enabled:
            return
        if epoch is not None:
            await self._upload_session(session_id, epoch)
            return
        try:
            await self._upload_session(session_id, None)
        except Exception:
            failures = self._retries.get(session_id, (0, 0))[0] + 1
            delay = min(300, 2 ** min(failures - 1, 9))
            self._retries[session_id] = (failures, asyncio.get_running_loop().time() + delay)
            if failures >= 3:
                _LOG.warning("Core ingest failed %d times for session %r", failures, session_id[:8])
        else:
            self._retries.pop(session_id, None)

    def _session_work(self, session_id: str, epoch: str | None) -> tuple[str, tuple[str, int] | None, list[_Batch]]:
        explicit_epoch = epoch is not None
        if epoch is None:
            epoch = self._store.epoch()
        deletion = self._store.core_upload_deletion(session_id)
        if deletion is not None:
            return epoch, None if explicit_epoch else deletion, []
        if explicit_epoch:
            finished_seq, partial_rows, _ = self._store.core_upload_position(session_id, epoch)
            return epoch, None, _build_batches(self._store, session_id, epoch, cursor=(finished_seq, partial_rows))
        return epoch, None, _build_batches(self._store, session_id, epoch)

    async def _upload_session(self, session_id: str, epoch: str | None) -> None:
        explicit_epoch = epoch is not None
        epoch, deletion, batches = await _run_in_thread(self._session_work, session_id, epoch)
        if not batches and (deletion is None or not deletion[1]):
            return
        async with httpx.AsyncClient(
            trust_env=False, transport=self._transport, timeout=30.0,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        ) as client:
            if deletion is not None:
                response = await client.post(self._url, json={
                    "session": {"externalSessionId": session_id, "provider": deletion[0]},
                    "deletedSessionIds": [session_id],
                })
                await _run_in_thread(self._store.finish_core_upload_deletion, session_id, epoch, _read_ack(response))
                return

            for batch in batches:
                if session_id in self._just_deleted:
                    return
                if explicit_epoch and self._before_batch is not None:
                    await self._before_batch()
                response = await client.post(self._url, content=batch.body)
                if response.is_client_error and not explicit_epoch:
                    _LOG.error("Core ingest rejected a batch for session %r", session_id[:8])
                    acked_seq = None
                else:
                    acked_seq = _read_ack(response)
                # Core's acknowledgment covers a session across epochs. A
                # backfill only advances the source cursor for the selected epoch.
                await _run_in_thread(
                    self._store.save_core_upload_progress,
                    session_id, epoch, batch.finished_seq, batch.partial_rows,
                    None if explicit_epoch else acked_seq,
                )
                if explicit_epoch and self._on_batch_uploaded is not None:
                    self._on_batch_uploaded(epoch, batch.finished_turns)
                self._retries.pop(session_id, None)
