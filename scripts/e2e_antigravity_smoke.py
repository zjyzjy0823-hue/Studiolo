"""Smoke-test real Antigravity ACP and print-mode quota reads on the local machine."""

import argparse
import asyncio
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent-node"))

from agent_node.adapters import antigravity
from agent_node.adapters.acp_support import parse_version


log = logging.getLogger("antigravity-smoke")


class SmokeError(RuntimeError):
    pass


class TracedRpc(antigravity.StdioJsonRpcProcess):
    async def call(self, method, params=None, **kwargs):
        fields = {key: params[key] for key in ("protocolVersion", "sessionId", "cursor") if key in (params or {})}
        log.info("RPC -> %s %s", method, json.dumps(fields))
        try:
            result = await super().call(method, params, **kwargs)
        except Exception as exc:
            log.error("RPC <- %s error=%s code=%s", method, type(exc).__name__, getattr(exc, "code", None))
            raise
        fields = {key: result[key] for key in ("agentInfo", "sessionId", "stopReason") if key in (result or {})}
        if method == "session/list":
            fields = {"count": len((result or {}).get("sessions") or []),
                      "hasNextPage": bool((result or {}).get("nextCursor"))}
        log.info("RPC <- %s %s", method, json.dumps(fields))
        return result

    async def notify(self, method, params=None):
        log.info("RPC -> %s %s", method, json.dumps(params or {}))
        await super().notify(method, params)


def is_native_binary(path: Path) -> bool:
    try:
        with path.open("rb") as executable:
            magic = executable.read(4)
    except OSError:
        return False
    return magic.startswith(b"MZ") or magic.hex() in {
        "7f454c46", "feedface", "cefaedfe", "feedfacf", "cffaedfe", "cafebabe", "bebafeca", "cafebabf", "bfbafeca",
    }


def default_command() -> str:
    for directory in os.get_exec_path():
        command = shutil.which("agy", path=directory)
        if command and is_native_binary(Path(command)):
            return str(Path(command).resolve())

    install_root = Path.home() / ".local" / "share" / "agy"
    installed = [path for path in install_root.glob("*/agy") if parse_version(path.parent.name)]
    for path in sorted(installed, key=lambda item: parse_version(item.parent.name), reverse=True):
        if os.access(path, os.X_OK) and is_native_binary(path):
            return str(path.resolve())
    raise SmokeError("找不到 agy 裸二进制，请用 --command 指定路径")


@contextmanager
def stage(report: dict[str, Any], name: str):
    try:
        yield
    except Exception as exc:
        error = {"stage": name, "type": type(exc).__name__}
        if isinstance(exc, SmokeError):
            error["message"] = str(exc)
        if code := getattr(exc, "code", None):
            error["code"] = code
        report.setdefault("errors", []).append(error)
        log.error("%s", json.dumps(error, ensure_ascii=False))
        raise


async def run_prompt(adapter, session_id, text, *, allow_ls=False, cancel_on_delta=False):
    events = []
    approvals = []
    request_id = uuid4().hex
    cancelled = False

    async def emit(event):
        nonlocal cancelled
        events.append(event)
        if cancel_on_delta and not cancelled and event["type"] in ("ThoughtDelta", "TextDelta"):
            cancelled = True
            await adapter.cancel(session_id=session_id, run_id=request_id)

    async def approve(_sid, call_id, description, risk):
        decision = "allow_once" if allow_ls and risk == "high" and description.strip() == "ls" else "deny"
        approvals.append((call_id, decision))
        log.info("RPC session/request_permission callId=%s risk=%s decision=%s", call_id, risk, decision)
        return decision

    async with asyncio.timeout(180):
        await adapter.send_prompt(session_id=session_id, text=text, request_id=request_id,
                                  emit=emit, request_approval=approve)
    terminal = [event for event in events if event["type"] in ("Completed", "Failed")]
    log.info("prompt requestId=%s events=%s terminal=%s", request_id, len(events),
             [(event["type"], event.get("code")) for event in terminal])
    expected = [("Failed", "cancelled")] if cancel_on_delta else [("Completed", None)]
    if [(event["type"], event.get("code")) for event in terminal] != expected:
        raise SmokeError(f"未收到预期的 prompt 终态 {expected}")
    if cancel_on_delta and not cancelled:
        raise SmokeError("未在流式输出期间发送取消")
    return events, approvals


async def smoke_prompts(adapter, cwd, report):
    with stage(report, "open_session"):
        session_id = (await adapter.open_session(cwd=str(cwd)))["sessionId"]
        report["sessionId"] = session_id

    with stage(report, "pong"):
        events, _ = await run_prompt(adapter, session_id, "回复 pong")
        report["textDeltas"] = sum(event["type"] == "TextDelta" for event in events)
        if not report["textDeltas"]:
            raise SmokeError("没有收到 TextDelta")

    with stage(report, "approval"):
        events, approvals = await run_prompt(
            adapter, session_id, "请使用终端工具执行且只执行命令 ls（不要添加参数），然后报告输出。", allow_ls=True,
        )
        allowed = {call_id for call_id, decision in approvals if decision == "allow_once"}
        if not any(event["type"] == "ToolCallUpdate" and event["callId"] in allowed
                   and event["status"] == "completed" for event in events):
            raise SmokeError("未收到批准后完成的 ls 工具调用")
        report["allowOnceCount"] = len(allowed)

    with stage(report, "cancel"):
        await run_prompt(adapter, session_id, "请逐行写出 1 到 1000 的数字，使用自然语言直接回答。", cancel_on_delta=True)
        report["cancelled"] = True
    return session_id


async def run_smoke(command: str | None, skip_prompt: bool) -> dict[str, Any]:
    report: dict[str, Any] = {"skipPrompt": skip_prompt, "ok": False}
    try:
        with stage(report, "resolve_command"):
            report["command"] = command = command or default_command()
        with TemporaryDirectory(prefix="antigravity-smoke-") as directory:
            cwd = Path(directory).resolve()
            root = Path.cwd().resolve() if skip_prompt else cwd
            adapter = antigravity.AntigravityAdapter((root,), command=command)
            try:
                with stage(report, "probe"):
                    probe = await adapter.probe()
                    report["probe"] = {"status": probe.status, "version": probe.version, "capabilities": probe.capabilities}
                    if probe.status != "ready":
                        raise SmokeError("Antigravity CLI 未就绪")
                with stage(report, "initialize"):
                    await adapter._ensure_acp()
                    if "list" not in adapter._session_capabilities:
                        raise SmokeError("Antigravity 未提供 session/list")

                session_id = None
                if not skip_prompt:
                    session_id = await smoke_prompts(adapter, cwd, report)
                    with stage(report, "restart_for_history"):
                        await adapter.close()

                with stage(report, "list_sessions"):
                    sessions = await adapter.list_sessions()
                    report["listedSessions"] = len(sessions)
                    if session_id and not any(row["sessionId"] == session_id for row in sessions):
                        raise SmokeError("列表没有返回刚创建的会话")
                if session_id:
                    with stage(report, "get_history"):
                        report["historyMessages"] = len(await adapter.get_history(session_id=session_id))
                        if not report["historyMessages"]:
                            raise SmokeError("没有重放会话消息")
                with stage(report, "subscription_quota"):
                    quota = await adapter.read_subscription_quota()
                    report["quota"] = {"status": quota["status"], "windows": len(quota["windows"])}
            finally:
                with stage(report, "close"):
                    await adapter.close()
    except Exception as exc:
        if not report.get("errors"):
            report["errors"] = [{"stage": "smoke", "type": type(exc).__name__}]
    report["ok"] = not report.get("errors")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--command", help="Override the native agy executable.")
    parser.add_argument("--skip-prompt", action="store_true", help="Only probe, initialize, list and read quota.")
    args = parser.parse_args()
    os.environ.pop("CLOUD_CODE_URL", None)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    log.setLevel(logging.INFO)
    with patch.object(antigravity, "StdioJsonRpcProcess", TracedRpc):
        report = asyncio.run(run_smoke(args.command, args.skip_prompt))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
