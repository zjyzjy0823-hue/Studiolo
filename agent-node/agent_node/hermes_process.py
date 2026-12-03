"""Causal identifiers shared by live Hermes events and transcript replay."""

from typing import Any
import json
import re

_PROCESS_ID = re.compile(r"proc_[A-Za-z0-9_-]+")
_NOTIFICATION = re.compile(r"^\[IMPORTANT: Background process (proc_[A-Za-z0-9_-]+)\b", re.MULTILINE)


def _process_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _PROCESS_ID.fullmatch(value) else None


def started_background_process(*results: Any) -> str | None:
    """Recognize Hermes' structured terminal result, never a printed ID alone."""
    for value in results:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                continue
        if not isinstance(value, dict):
            continue
        output = value.get("output")
        if isinstance(output, str) and output.strip().lower() == "background process started":
            if process_id := _process_id(value.get("session_id") or value.get("process_id")):
                return process_id
    return None


def completion_process(payload: dict[str, Any]) -> str | None:
    """Accept only a typed completion, not user prose or a nearby status event."""
    if payload.get("display_kind") != "process_complete" and payload.get("source") != "process_complete":
        return None
    meta = payload.get("display_metadata")
    explicit = (meta.get("process_id") if isinstance(meta, dict) else None) or payload.get("process_id")
    if process_id := _process_id(explicit):
        return process_id
    content = payload.get("content", payload.get("text"))
    if isinstance(content, str) and content.startswith("[IMPORTANT: Background process "):
        ids = set(_NOTIFICATION.findall(content))
        # A provider can batch completions; one view cannot assume ownership of that batch.
        if len(ids) == 1:
            return next(iter(ids))
    return None


def is_completion(payload: dict[str, Any]) -> bool:
    return payload.get("display_kind") == "process_complete" or payload.get("source") == "process_complete"


def completion_exit_code(payload: dict[str, Any]) -> int | None:
    if not completion_process(payload):
        return None
    if type(exit_code := payload.get("exit_code")) is int:
        return exit_code
    content = payload.get("content", payload.get("text"))
    if isinstance(content, str) and content:
        first = content.splitlines()[0]
        if _NOTIFICATION.match(first) and (match := re.search(r"\(exit code (-?\d+)(?:, [A-Z]+)?\)", first)):
            return int(match[1])
    return None


def annotate_background_history(rows: list[Any]) -> list[Any]:
    """Preserve causal grouping in the legacy HTTP/WS transcript projection."""
    from hashlib import sha256

    rendered: list[Any] = []
    owners: dict[str, set[str]] = {}
    bindings: dict[str, list[dict]] = {}
    active_rows: list[dict] = []
    exits: dict[str, int] = {}
    episode = None
    cause = None
    active_background = False
    for raw in rows:
        if not isinstance(raw, dict):
            rendered.append(raw)
            continue
        row = dict(raw)
        role = row.get("role")
        if row.get("display_kind") == "hidden":
            continue
        if role == "user":
            active_rows = []
            active_background = False
            cause = completion_process(row)
            if cause and (exit_code := completion_exit_code(row)) is not None:
                exits[cause] = exit_code
            known = owners.get(cause, set())
            if is_completion(row):
                # An unknown completion still isn't a user prompt. Only drop its
                # visual boundary when we can restore it as part of the episode.
                if len(known) == 1:
                    episode = next(iter(known))
                    active_background = True
                    continue
                episode = None
                row["role"] = "system"
            else:
                identifier = row.get("row_id", row.get("id", row.get("turn_id")))
                episode = f"hermes-history-{identifier}" if identifier is not None else None
        elif role == "assistant":
            active_rows.append(row)
            if active_background and episode:
                row["episodeId"] = episode
                if cause:
                    row["causedByProcessId"] = cause
        elif (role == "tool" or row.get("tool_call_id")) and row.get("name") in (None, "terminal"):
            if process := started_background_process(row.get("content", row.get("text"))):
                if episode is None:
                    call_id = row.get("tool_call_id")
                    if isinstance(call_id, str) and call_id:
                        episode = f"hermes-tool-{sha256(call_id.encode()).hexdigest()[:24]}"
                row["processId"] = process
                bindings.setdefault(process, []).append(row)
                if episode:
                    active_background = True
                    row["episodeId"] = episode
                    owners.setdefault(process, set()).add(episode)
                    for message in active_rows:
                        message["episodeId"] = episode
        rendered.append(row)
    for process, code in exits.items():
        for row in bindings.get(process, []):
            row["processExitCode"] = code
    return rendered
