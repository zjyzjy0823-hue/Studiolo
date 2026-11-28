"""Pure normalizers for Antigravity ACP payloads."""

from datetime import datetime
import json
import math
import re
from typing import Any

from .base import safe_token_int


_VERSION = re.compile(r"\bv?(\d+(?:\.\d+)+)\b")
_TOOL_STATUS = {
    "pending": "running",
    "in_progress": "running",
    "completed": "completed",
    "failed": "error",
    "error": "error",
}
_QUOTA_WINDOWS = {"5h": ("primary", 300), "weekly": ("secondary", 10080), "monthly": ("monthly", None)}


def _quota_reset_epoch(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is not None:
            epoch = int(instant.timestamp())
            if 0 < epoch <= 253402300799:
                return epoch
    except (ValueError, OverflowError, OSError):
        pass
    return None


def parse_quota_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize the print-mode quota response without stamping a read time."""
    windows: list[dict[str, Any]] = []
    if payload.get("status") != "SUCCESS":
        return {"status": "no_data", "windows": windows}

    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    for group in groups if isinstance(groups, list) else ():
        if not isinstance(group, dict):
            continue
        name, buckets = group.get("name"), group.get("buckets")
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            window, fraction = bucket.get("window"), bucket.get("remaining_fraction")
            if not isinstance(window, str) or window not in _QUOTA_WINDOWS:
                continue
            if type(fraction) not in (int, float) or (isinstance(fraction, float) and not math.isfinite(fraction)):
                continue
            kind, minutes = _QUOTA_WINDOWS[window]
            windows.append({
                "group": name, "kind": kind, "windowMinutes": minutes,
                "remainingPercent": round(max(0.0, min(1.0, fraction)) * 100, 1),
                "resetsAt": _quota_reset_epoch(bucket.get("reset_time")),
            })
            if len(windows) == 16:
                return {"status": "ready", "windows": windows}
    return {"status": "ready" if windows else "no_data", "windows": windows}


def parse_version(value: str) -> tuple[int, ...]:
    match = _VERSION.search(value)
    return tuple(map(int, match[1].split("."))) if match else ()


def version_at_least(value: tuple[int, ...] | str, minimum: tuple[int, ...] | str) -> bool:
    version = parse_version(value) if isinstance(value, str) else value
    floor = parse_version(minimum) if isinstance(minimum, str) else minimum
    width = max(len(version), len(floor))
    return bool(version and floor) and (
        version + (0,) * (width - len(version)) >= floor + (0,) * (width - len(floor))
    )


def split_tier(
    current: str, families: list[dict[str, str]], efforts: list[str],
) -> tuple[str | None, str | None]:
    family = max(
        (item["id"] for item in families if current == item["id"] or current.startswith(item["id"] + "-")),
        key=len, default=None,
    )
    if family is None:
        return None, None
    suffix = current[len(family) + 1:]
    return family, suffix if suffix in efforts else None


def model_config_options(session: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {option["id"]: option for option in session.get("configOptions") or []
            if isinstance(option, dict) and option.get("type") == "select" and isinstance(option.get("id"), str)}


def parse_model_state(session: dict[str, Any]) -> dict[str, Any]:
    configs = model_config_options(session)
    model = configs.get("model", {})
    thought = configs.get("thought_level", {})
    families = [{"id": option["value"], "label": option.get("name") or option["value"]}
                for option in model.get("options") or [] if isinstance(option, dict) and option.get("value")]
    efforts = [str(option["value"]).lower() for option in thought.get("options") or []
               if isinstance(option, dict) and option.get("value")]
    current = (session.get("models") or {}).get("currentModelId") or ""
    family, effort = split_tier(current, families, efforts)
    return {"families": families, "efforts": efforts,
            "currentFamily": family or str(model.get("currentValue") or "") or None,
            "currentEffort": effort or str(thought.get("currentValue") or "") or None}


def normalize_usage(raw: dict[str, Any]) -> dict[str, int]:
    cached = safe_token_int(raw.get("cachedReadTokens"))
    input_total = safe_token_int(raw.get("inputTokens")) + cached
    output = safe_token_int(raw.get("outputTokens"))
    return {
        "inputTokens": input_total,
        "cachedInputTokens": cached,
        "outputTokens": output,
        "reasoningTokens": safe_token_int(raw.get("thoughtTokens")),
        "totalTokens": safe_token_int(raw.get("totalTokens")) or input_total + output,
    }


def extract_diff_content(content_list: Any) -> str | None:
    for item in content_list if isinstance(content_list, list) else ():
        if isinstance(item, dict) and item.get("type") == "diff":
            new_text = item.get("newText")
            if isinstance(new_text, str):
                return new_text
            if isinstance(patch := item.get("patch"), str):
                return patch
    return None


def permission_option_id(options: list[dict[str, Any]], decision: str) -> str | None:
    kinds = {"allow_once": ("allow_once",), "allow_session": ("allow_always", "allow_once")}
    for kind in kinds.get(decision, ("reject_once",)):
        for option in options:
            if option.get("kind") == kind:
                return option["optionId"]
    return None


def update_steps_items(raw: Any) -> list[dict[str, Any]] | None:
    steps = raw.get("steps") if isinstance(raw, dict) else None
    if not isinstance(steps, list):
        return None
    return [
        {"id": f"todo-{index}", "content": step["title"], "priority": "medium",
         "status": "completed" if step.get("status") == "done" else (step.get("status") or "pending")}
        for index, step in enumerate(steps, 1)
        if isinstance(step, dict) and isinstance(step.get("title"), str)
    ]


def _tool_output(raw: Any, content: Any) -> str | None:
    if raw is not None:
        return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    texts = []
    for item in content if isinstance(content, list) else ():
        if not isinstance(item, dict):
            continue
        block = item.get("content") if item.get("type") == "content" else item
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
    return "\n".join(texts) if texts else extract_diff_content(content)


def normalize_tool_update(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "callId": params.get("toolCallId"),
        "name": params.get("name"),
        "title": params.get("title"),
        "kind": params.get("kind"),
        "status": _TOOL_STATUS.get(params.get("status"), "running"),
        "input": params.get("rawInput"),
        "output": _tool_output(params.get("rawOutput"), params.get("content")),
    }


def normalize_tool_call(params: dict[str, Any]) -> dict[str, Any]:
    tool = normalize_tool_update(params)
    tool["name"] = tool["name"] or tool["title"] or "tool"
    return tool
