"""Readiness of an already-registered Node for durable, isolated workspace runs.

A registration is a routing identity, not a capacity reservation or an execution receipt.
Only the adapter report from the currently authenticated socket supplies live capability data.
"""
from collections.abc import Iterable, Mapping
from typing import Literal

from .schemas import AdapterInfo


RouteState = Literal["offline", "provider_not_ready", "capability_missing", "ready"]
RouteProvider = Literal["opencode", "hermes", "codex", "openclaw", "antigravity"]
WORKSPACE_CAPABILITIES = frozenset({"orch.worktree.v1", "orch.dispatch.v2"})


def ready_adapter_capabilities(rows: Iterable[AdapterInfo]) -> dict[str, frozenset[str]]:
    """Replace (never merge) the prior report. Ambiguous duplicate providers cannot route."""
    caps: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    for row in rows:
        if row.provider in seen:
            caps.pop(row.provider, None)
        elif row.status == "ready":
            caps[row.provider] = frozenset(row.capabilities)
        seen.add(row.provider)
    return caps


def explicit_ready_providers(rows: Iterable[AdapterInfo]) -> frozenset[str]:
    # Legacy capabilities-only reports retain v1 semantics, but cannot claim the newer
    # workspace route was probed ready. ready_adapter_capabilities separately rejects duplicates.
    return frozenset(row.provider for row in rows if "status" in row.model_fields_set and row.status == "ready")


def workspace_route_state(
    live: Mapping[str, frozenset[str]], provider: str, explicit_ready: frozenset[str],
) -> tuple[RouteState, list[str]]:
    if provider not in live or provider not in explicit_ready:
        return "provider_not_ready", []
    missing = sorted(WORKSPACE_CAPABILITIES - live[provider])
    return ("capability_missing" if missing else "ready"), missing
