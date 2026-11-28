"""Smoke-test the real Codex app-server and managed OpenCode serve adapters."""

import argparse
import asyncio
from contextlib import AsyncExitStack, contextmanager
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_node.adapters.codex import CodexAdapter, _turn_defaults
from agent_node.adapters.opencode import OpenCodeAdapter

PROMPT = "Use the shell tool to run echo e2e-approval and report the output."


@contextmanager
def stage(errors: list[dict[str, str]], name: str):
    try:
        yield
    except Exception as exc:
        # Upstream exception messages can include credentials or account data.
        errors.append({"stage": name, "type": type(exc).__name__})
        raise


async def cleanup(errors, name, operation, **kwargs):
    with stage(errors, name):
        await operation(**kwargs)


async def approval_prompt(
    adapter: CodexAdapter | OpenCodeAdapter,
    session_id: str,
    options: dict[str, str],
    decision: str,
    approvals: list[tuple[str, str]],
) -> None:
    terminal_events = set()

    async def emit(event: dict[str, Any]) -> None:
        if event["type"] in ("Failed", "Completed"):
            terminal_events.add(event["type"])

    async def approve(_sid: str, _call_id: str, description: str, _risk: str) -> str:
        approvals.append((description, decision))
        return decision

    async with asyncio.timeout(180):
        await adapter.send_prompt(
            session_id=session_id, text=PROMPT, request_id=uuid4().hex,
            emit=emit, request_approval=approve, options=options,
        )
    if terminal_events != {"Completed"}:
        raise RuntimeError("Prompt did not complete successfully")
    if not approvals:
        raise AssertionError("Prompt did not request approval")


async def smoke_codex(cwd, with_prompts, report, approvals, errors):
    adapter = CodexAdapter((ROOT,))

    async def close():
        # CodexAdapter uses the base close() implementation. Stop its RPC process directly.
        if adapter._proc is not None:
            await adapter._proc.stop()

    async with AsyncExitStack() as stack:
        stack.push_async_callback(cleanup, errors, "codex.close", close)
        with stage(errors, "codex.probe"):
            probe = await adapter.probe()
            report["probe"] = {"status": probe.status, "version": probe.version}
            if probe.status != "ready":
                raise RuntimeError("Codex CLI unavailable")

        with stage(errors, "codex.read_account"):
            account = await adapter.read_account()
            report["account"] = {key: account.get(key) for key in ("type", "planType")} if account else None
        with stage(errors, "codex.read_usage"):
            usage = await adapter.read_usage()
            report["usageSummary"] = usage["summary"] if usage is not None else None
        with stage(errors, "codex.list_skills"):
            report["skillsCount"] = len(await adapter.list_skills(cwds=[cwd]))
        with stage(errors, "codex.read_config"):
            config = await adapter.read_config()
            report["configKeys"] = sorted(config["config"] or {}) if config is not None else None
        with stage(errors, "codex.list_mcp_servers"):
            report["mcpServers"] = [
                {"name": server["name"], "status": server["status"]}
                for server in await adapter.list_mcp_servers()
            ]

        with stage(errors, "codex.open_session"):
            session = await adapter.open_session(cwd=cwd)
            report["sessionId"] = session["sessionId"]
            stack.push_async_callback(
                cleanup, errors, "codex.delete_session", adapter.delete_session, session_id=session["sessionId"],
            )
        if with_prompts:
            with stage(errors, "codex.thread/start"):
                proc = await adapter._ensure_proc()
                result = await proc.call("thread/start", {
                    "cwd": cwd, "approvalPolicy": "untrusted", "sandbox": "read-only",
                })
                session_id = result["thread"]["id"]
                stack.push_async_callback(
                    cleanup, errors, "codex.delete_approval_session", adapter.delete_session, session_id=session_id,
                )
                adapter._defaults[session_id] = _turn_defaults(result)
                report["approvalSessionId"] = session_id
            with stage(errors, "codex.send_prompt"):
                await approval_prompt(adapter, session_id, {"model": "gpt-6-luna", "effort": "low"}, "accept", approvals)
            with stage(errors, "codex.fork_session"):
                fork = await adapter.fork_session(session_id=session_id)
                if not fork or fork["sessionId"] == session_id:
                    raise AssertionError("Codex did not create a distinct fork")
                fork_id = fork["sessionId"]
                stack.push_async_callback(
                    cleanup, errors, "codex.delete_fork", adapter.delete_session, session_id=fork_id,
                )
                report["forkSessionId"] = fork_id
            with stage(errors, "codex.get_history"):
                report["historyCount"] = len(await adapter.get_history(session_id=fork_id))
                if report["historyCount"] == 0:
                    raise AssertionError("Codex fork history is empty")


async def smoke_opencode(cwd, with_prompts, report, approvals, errors):
    adapter = OpenCodeAdapter((ROOT,), serve_url="http://127.0.0.1:4098", auto_start=True)
    async with AsyncExitStack() as stack:
        stack.push_async_callback(cleanup, errors, "opencode.close", adapter.close)
        with stage(errors, "opencode.probe"):
            probe = await adapter.probe()
            report["probe"] = {"status": probe.status, "version": probe.version}
            if probe.status != "ready":
                raise RuntimeError("OpenCode serve unavailable")
        with stage(errors, "opencode.service_status"):
            service = adapter.service_status()
            report["serviceStatus"] = service
            if not (service["managed"] and service["running"]):
                raise RuntimeError("Expected a running managed serve on port 4098")
        with stage(errors, "opencode.read_auth_status"):
            auth = await adapter.read_auth_status()
            report["auth"] = {key: len(auth[key]) for key in ("connected", "providers")} if auth is not None else None
        with stage(errors, "opencode.list_skills"):
            report["skillsCount"] = len(await adapter.list_skills())
        with stage(errors, "opencode.read_config"):
            config = await adapter.read_config()
            report["configKeys"] = sorted(config) if config is not None else None
        with stage(errors, "opencode.list_models"):
            report["modelsCount"] = len(await adapter.list_models())

        with stage(errors, "opencode.open_session"):
            session = await adapter.open_session(cwd=cwd)
            session_id = session["sessionId"]
            stack.push_async_callback(
                cleanup, errors, "opencode.delete_session", adapter.delete_session, session_id=session_id,
            )
            report["sessionId"] = session_id
        if with_prompts:
            with stage(errors, "opencode.create_approval_session"):
                async with adapter._client() as client:
                    prefix = await adapter._detect_api_prefix(client)
                    body = {"permission": [{"permission": "bash", "pattern": "*", "action": "ask"}]}
                    if prefix:
                        body["location"] = {"directory": cwd}
                    response = await client.post(
                        f"{adapter.serve_url}{prefix}/session", json=body,
                        params=None if prefix else {"directory": cwd},
                    )
                    payload = adapter._require_json_or_no_content(response)
                    approval_id = payload.get("data", payload)["id"]
                stack.push_async_callback(
                    cleanup, errors, "opencode.delete_approval_session", adapter.delete_session, session_id=approval_id,
                )
                report["approvalSessionId"] = approval_id
            with stage(errors, "opencode.send_prompt"):
                await approval_prompt(adapter, approval_id, {"model": "opencode-go/hy4-flash-free"}, "allow_once", approvals)
        with stage(errors, "opencode.fork_session"):
            fork = await adapter.fork_session(session_id=session_id)
            if fork is None:
                if probe.version != "opencode-2.x":
                    raise AssertionError("OpenCode 1.x did not create a fork")
                report["forkSessionId"] = None
            else:
                fork_id = fork["sessionId"]
                if fork_id == session_id:
                    raise AssertionError("OpenCode did not create a distinct fork")
                stack.push_async_callback(
                    cleanup, errors, "opencode.delete_fork", adapter.delete_session, session_id=fork_id,
                )
                report["forkSessionId"] = fork_id
        with stage(errors, "opencode.get_todo"):
            todos = await adapter.get_todo(session_id=session_id)
            report["todoCount"] = len(todos) if todos is not None else None


async def run_smoke(with_prompts: bool) -> dict[str, Any]:
    report: dict[str, Any] = {"codex": {}, "opencode": {}, "approvals": {}, "ok": False}
    approvals: dict[str, list[tuple[str, str]]] = {"codex": [], "opencode": []}
    errors: list[dict[str, str]] = []
    try:
        tmp_root = ROOT / ".e2e-tmp"
        tmp_root.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="native-smoke-", dir=tmp_root) as cwd:
            await smoke_codex(cwd, with_prompts, report["codex"], approvals["codex"], errors)
            await smoke_opencode(cwd, with_prompts, report["opencode"], approvals["opencode"], errors)
    except Exception as exc:
        if not errors:
            errors.append({"stage": "smoke", "type": type(exc).__name__})
    report["approvals"] = {provider: len(records) for provider, records in approvals.items()}
    report["ok"] = not errors
    if errors:
        report["errors"] = errors
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-prompts", action="store_true", help="Run real prompts and exercise approval callbacks.")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    report = asyncio.run(run_smoke(args.with_prompts))
    for error in report.get("errors", []):
        print(f"{error['stage']} failed ({error['type']})", file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
