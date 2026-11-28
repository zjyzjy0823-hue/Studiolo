"""Pure normalizers for Antigravity ACP payloads."""

import json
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
    return None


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
