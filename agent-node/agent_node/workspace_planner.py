"""Private draft-only RPC. The model is data, never an AgentAdapter or command."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from uuid import UUID

from .config import NodeConfig, load_hermes_planner_home

CAPABILITY = "workspace.plan_draft.v1"
RESULT = "WorkspacePlanDraftResult"
PROVIDERS = {"codex", "opencode", "hermes", "antigravity", "openclaw"}
TASK_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
SENSITIVE = re.compile(
    r"""[/\\]|-----BEGIN |(?:\bBearer\s+|Basic\s+[A-Za-z0-9+/=]{12,}|"""
    r"""(?:api[-_ ]?key|access[-_ ]?key|credential|password|passwd|token|secret|cookie|authorization|密码|密钥|令牌)[\w -]{0,12}[\s\x22']*[:=：]|"""
    r"""(?:sk[-_]|sn_live_|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA)[a-z0-9_-]{6,}|"""
    r"""(?:https?|file|ssh|ftp|data):|\x60\x60\x60|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)""", re.IGNORECASE)


def uuid_text(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _text(value: object, limit: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and not SENSITIVE.search(unicodedata.normalize("NFKC", value))
            and not any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in value))


def _fields(obj: object, names: str) -> bool:
    return isinstance(obj, dict) and set(obj) == set(names.split())


def _input(frame: dict, node_id: str) -> dict:
    if (not _fields(frame, "type provider _rpcId goal candidates") or frame["type"] != "workspace.plan_draft"
            or frame["provider"] != "hermes" or not uuid_text(frame["_rpcId"]) or not _text(frame["goal"], 2000)):
        raise ValueError
    rows = frame["candidates"]
    if not isinstance(rows, list) or len(rows) > 5:
        raise ValueError
    seen = set()
    for row in rows:
        if (not _fields(row, "nodeId provider models") or not uuid_text(row["nodeId"])
                or row["nodeId"] != node_id or not isinstance(row["provider"], str)
                or row["provider"] not in PROVIDERS or row["provider"] in seen or row["models"] != []):
            raise ValueError
        seen.add(row["provider"])
    return {"goal": frame["goal"].strip(), "candidates": rows}


def _unique_pairs(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj


def validate_plan(raw: bytes, candidates: list) -> list:
    if not raw or len(raw) > 65536:
        raise ValueError
    plan = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if not _fields(plan, "tasks") or not isinstance(plan["tasks"], list) or not 1 <= len(plan["tasks"]) <= 12:
        raise ValueError
    allowed = {(row["nodeId"], row["provider"]) for row in candidates}
    graph: dict[str, set[str]] = {}
    for t in plan["tasks"]:
        if not _fields(t, "id title description dependsOn acceptanceCriteria recommendation"):
            raise ValueError
        key, deps, checks, rec = t["id"], t["dependsOn"], t["acceptanceCriteria"], t["recommendation"]
        if (not isinstance(key, str) or not TASK_ID.fullmatch(key) or key in graph or key in {"constructor", "prototype"}
                or not _text(t["title"], 160) or not _text(t["description"], 1200)
                or not isinstance(deps, list) or len(deps) > 11
                or any(not isinstance(d, str) or not TASK_ID.fullmatch(d) for d in deps) or len(set(deps)) != len(deps)
                or not isinstance(checks, list) or not 1 <= len(checks) <= 6 or any(not _text(c, 240) for c in checks)
                or not _fields(rec, "nodeId provider model") or rec["model"] is not None):
            raise ValueError
        if (rec["nodeId"], rec["provider"]) != (None, None) and not (
                uuid_text(rec["nodeId"]) and isinstance(rec["provider"], str)
                and (rec["nodeId"], rec["provider"]) in allowed):
            raise ValueError
        graph[key] = set(deps)
    # Unknown dependencies never become ready; neither do cycles.
    done: set[str] = set()
    while ready := {k for k, deps in graph.items() if k not in done and deps <= done}:
        done |= ready
    if len(done) != len(graph):
        raise ValueError
    return plan["tasks"]


class WorkspacePlanner:
    def __init__(self, config: NodeConfig):
        self.config = config
        self.busy = False

    def _home(self) -> Path | None:
        if os.name != "posix":  # No audited Windows ACL verification yet.
            return None
        return load_hermes_planner_home(
            {"enabled": True, "profileHome": str(self.config.hermes_planner_home or "")}, self.config.allowed_roots)

    async def _run(self, home: Path, operation: str, data: bytes = b"") -> tuple[int, bytes]:
        # Explicit small environment: no inherited Node token, provider keys, proxies, Python path or tracing.
        env = {"HERMES_HOME": str(home)}
        worker = Path(__file__).resolve().with_name("hermes_planner_worker.py")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-B", str(worker), operation,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=env, cwd=worker.parent,
        )
        try:
            async with asyncio.timeout(3 if operation == "probe" else 40):
                out, _ = await child.communicate(data)
                return child.returncode, out
        finally:
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                await child.wait()

    async def available(self) -> bool:
        home = self._home()
        if home is None:
            return False
        try:
            code, _ = await self._run(home, "probe")
            return code == 0
        except (OSError, TimeoutError):
            return False

    async def draft(self, frame: dict, node_id: str) -> dict:
        home = self._home()
        if home is None or not uuid_text(node_id):
            return {"ok": False, "code": "planner_unavailable"}
        try:
            payload = _input(frame, node_id)
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_plan"}
        if self.busy:
            return {"ok": False, "code": "planner_busy"}
        self.busy = True
        try:
            code, out = await self._run(home, "plan", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if code == 4:
                return {"ok": False, "code": "planner_timeout"}
            if code == 3:
                return {"ok": False, "code": "invalid_plan"}
            if code != 0:
                return {"ok": False, "code": "planner_unavailable"}
            return {"ok": True, "tasks": validate_plan(out, payload["candidates"])}
        except TimeoutError:
            return {"ok": False, "code": "planner_timeout"}
        except OSError:
            return {"ok": False, "code": "planner_unavailable"}
        except (ValueError, TypeError, RecursionError):
            return {"ok": False, "code": "invalid_plan"}
        finally:
            self.busy = False
