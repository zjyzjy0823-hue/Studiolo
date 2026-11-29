#!/usr/bin/env python3
"""Run with agent-node/.venv/bin/python scripts/probe_canonical_gateway.py."""

import argparse
import json
import socket
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.sync.client import connect


REPORT = Path(__file__).resolve().parents[1] / "docs/probe-canonical-gateway-2026-11-29.md"
ENDPOINT = "ws://127.0.0.1:49383/api/ws"
CONTROL_SOCKET = Path.home() / ".hermes/gateway.sock"
OLD_SESSION = "20261129_010708_d74bb9"


class RpcError(Exception):
    def __init__(self, error):
        self.code = error.get("code")
        self.message = error.get("message", "")


def error_summary(exc):
    if isinstance(exc, RpcError):
        return f"RPC {exc.code} {exc.message}".strip()
    return type(exc).__name__


def fields(value):
    return ", ".join(sorted(value)) or "（无）"


def paths(value, key, prefix="$"):
    if isinstance(value, dict):
        for name, child in value.items():
            path = f"{prefix}.{name}"
            if name == key:
                yield path, child
            yield from paths(child, key, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from paths(item, key, f"{prefix}[{index}]")


def schema(value):
    if isinstance(value, dict):
        return {key: schema(child) for key, child in value.items()}
    if isinstance(value, list):
        return [schema(value[0])] if value else []
    return type(value).__name__


class Gateway:
    def __init__(self, ws):
        self.ws = ws
        self.request_id = 0
        self.events = []

    def receive(self, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        frame = json.loads(self.ws.recv(timeout=remaining))
        if frame.get("method") == "event":
            self.events.append(frame["params"])
        return frame

    def call(self, method, **params):
        self.request_id += 1
        request_id = self.request_id
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
        deadline = monotonic() + 30
        while True:
            frame = self.receive(deadline)
            if frame.get("id") != request_id:
                continue
            if "error" in frame:
                raise RpcError(frame["error"])
            return frame["result"]

    def prompt_events(self, session_ids, admission):
        deadline = monotonic() + 120
        events = []
        cursor = 0
        while True:
            while cursor < len(self.events):
                event = self.events[cursor]
                cursor += 1
                payload = event.get("payload") or {}
                event_admission = event.get("admission_id") or payload.get("admission_id")
                if event.get("session_id") not in session_ids and not (admission and event_admission == admission):
                    continue
                if admission and event_admission and event_admission != admission:
                    continue
                events.append(event)
                if event["type"] == "message.complete":
                    return events, "收到终止帧"
            try:
                self.receive(deadline)
            except Exception as exc:
                return events, error_summary(exc)


class Report:
    def __init__(self):
        self.rows = []
        self.conclusions = {}
        self.failed = False
        self.secrets = []

    def add(self, name, outcome, output, *, conclusion=None, failed=False):
        self.rows.append((name, outcome, output))
        if conclusion:
            self.conclusions[conclusion] = f"{name}。{outcome}。{output}"
        self.failed |= failed

    def rpc(self, name, call, describe=fields, *, conclusion=None):
        try:
            result = call()
            self.add(name, "成功", describe(result), conclusion=conclusion)
            return result
        except Exception as exc:
            self.add(name, "失败", error_summary(exc), conclusion=conclusion, failed=True)
            return None

    def render(self):
        def cell(value):
            for secret in self.secrets:
                value = value.replace(secret, "<redacted>")
            return value.replace("\n", " ").replace("|", "\\|")

        lines = [
            "# Canonical Hermes gateway · P-0 实测",
            "",
            f"执行时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
            "",
            "| 验证项 | 结果 | 观测 |",
            "|---|---|---|",
            *("| " + " | ".join(map(cell, row)) + " |" for row in self.rows),
            "",
            "## U1–U6 结论",
            "",
            *(f"- **{key}** {cell(self.conclusions.get(key, '未执行'))}" for key in
              ("U1", "U2", "U3", "U4", "U5", "U6")),
            "",
        ]
        return "\n".join(lines)


@contextmanager
def attach(report):
    attached = subprocess.run(
        ["hermes", "gateway", "attach", "--json"], capture_output=True, check=True, timeout=15,
    )
    data = json.loads(attached.stdout)
    url, protocols = data["url"], data["protocols"]
    report.secrets.extend(p.removeprefix("hermes-gateway-ticket.") for p in protocols if
                          p.startswith("hermes-gateway-ticket.") and p.removeprefix("hermes-gateway-ticket."))
    if isinstance(data.get("ticket"), str) and data["ticket"]:
        report.secrets.append(data["ticket"])
    parsed = urlsplit(url)
    if f"{parsed.scheme}://{parsed.netloc}{parsed.path}" != ENDPOINT or parsed.query or parsed.fragment:
        raise ValueError("unexpected canonical gateway endpoint")
    versions = [p for p in protocols if not p.startswith("hermes-gateway-ticket.")]
    report.add("hermes gateway attach", "成功", f"url={ENDPOINT}; protocols={', '.join(versions)}（凭证已省略）")
    with connect(url, subprotocols=protocols, open_timeout=10, close_timeout=2,
                 ping_interval=None, proxy=None) as ws:
        yield Gateway(ws)


def identify(request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(CONTROL_SOCKET))
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as response:
            return json.loads(response.readline(524_289))


def probe_control(report):
    requests = ({"command": "identify"}, {"protocol": 1, "verb": "identify", "id": 1})
    for request in requests:
        name = "Unix socket " + json.dumps(request, ensure_ascii=False)
        try:
            result = identify(request)
            origins = [f"{path}={value}" for path, value in paths(result, "api_origin")]
            output = f"字段结构 `{json.dumps(schema(result), ensure_ascii=False, sort_keys=True)}`"
            if not result.get("ok"):
                output += f"；error={result.get('error')}"
            output += "；" + ("；".join(origins) if origins else "未返回 api_origin")
            ok = bool(result.get("ok") and origins)
            report.add(name, "成功" if ok else "未取得 origin", output, conclusion="U5")
            if ok:
                return
        except Exception as exc:
            report.add(name, "失败", error_summary(exc), conclusion="U5")
    report.failed = True


def describe_resume(result):
    keys = ("runtime_id", "cwd")
    details = [f"{path}={value}" for key in keys for path, value in paths(result, key)]
    missing = [key for key in keys if key not in result]
    return f"字段 {fields(result)}；" + ("；".join(details) or "无 runtime_id/cwd") + (
        f"；顶层缺 {'、'.join(missing)}" if missing else ""
    )


def describe_counts(result):
    names = ("usedTokens", "capacityTokens", "context_tokens", "context_length", "context_used", "context_max")
    counts = [f"{path}={value}" for name in names for path, value in paths(result, name)]
    missing = [name for name in names[:2] if not list(paths(result, name))]
    return (f"字段 {fields(result)}；" + ("；".join(counts) or "无可识别计数")
            + (f"；缺 {'、'.join(missing)}" if missing else ""))


def probe_temporary(gateway, report, old_session):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    title = f"studiolo-compaction-probe-{stamp}"
    created = report.rpc("session.create", lambda: gateway.call(
        "session.create", request_id=uuid4().hex, source="gui", title=title, cwd="/tmp",
    ), lambda result: f"title={title}；字段 {fields(result)}")
    if created is None:
        return
    sid = created.get("stored_session_id") or created.get("session_id")
    if not isinstance(sid, str) or not sid or sid == old_session or sid.startswith("2026"):
        report.add("临时会话隔离检查", "失败", "create 未返回可安全使用的临时 ID", failed=True)
        return

    def resume():
        return gateway.call("session.resume", session_id=sid, omit_messages=True)

    def mutate(operation, payload):
        snapshot = resume()
        if snapshot.get("stored_session_id", snapshot.get("session_id")) != sid:
            raise ValueError("mutate owner mismatch")
        return gateway.call(
            "session.mutate", session_id=sid, request_id=uuid4().hex, operation=operation, payload=payload,
            expected_revision=snapshot["revision"], expected_generation=snapshot["execution_generation"],
        )

    try:
        snapshot = report.rpc("临时会话 session.resume", resume, describe_resume)
        if snapshot is not None:
            if snapshot.get("stored_session_id", snapshot.get("session_id")) != sid:
                raise ValueError("resume owner mismatch")
            gateway.events.clear()
            receipt = report.rpc("临时会话 prompt.submit", lambda: gateway.call(
                "prompt.submit", session_id=sid, text="只回复 OK", submission_id=uuid4().hex,
            ))
            if receipt is not None:
                events, end = gateway.prompt_events({sid, snapshot.get("runtime_id") or sid}, receipt.get("admission_id"))
                types = [event["type"] for event in events]
                deltas = sum(event["type"] in ("message.delta", "message.token")
                             and bool((event.get("payload") or {}).get("text")) for event in events)
                kinds = [(event.get("payload") or {}).get("kind") for event in events if event["type"] == "status.update"]
                complete = next((event.get("payload") or {} for event in events if event["type"] == "message.complete"), {})
                output = (f"TextDelta 对应的非空增量 {deltas} 帧；message.complete {types.count('message.complete')} 帧"
                          f"（status={complete.get('status')}）；status.update kinds={json.dumps(kinds)}"
                          f"；session.usage {types.count('session.usage')} 帧；原始事件 {', '.join(types) or '无'}；{end}")
                ok = bool(deltas and "message.complete" in types and complete.get("status") not in ("error", "failed"))
                report.add("临时会话流式事件", "成功" if ok else "未通过", output, conclusion="U2", failed=not ok)

        transcript = report.rpc("session.transcript(order=latest, limit=20)", lambda: gateway.call(
            "session.transcript", session_id=sid, order="latest", limit=20,
        ), conclusion="U3")
        if transcript is not None:
            rows = transcript["rows"]
            for index, row in enumerate(rows, start=1):
                report.add(f"transcript 行 {index}", str(row.get("row_kind")), fields(row))
            kinds = {row.get("row_kind") for row in rows}
            tools = any(row.get("role") == "tool" or row.get("tool_calls") or row.get("tool_call_id") for row in rows)
            report.conclusions["U3"] = (
                f"transcript 返回 {len(rows)} 行，row_kind={', '.join(sorted(map(str, kinds))) or '无'}"
                f"；压缩行{'已观察' if 'compaction' in kinds else '未观察'}，"
                f"工具行{'已观察' if tools else '未观察'}；各行字段见表。"
            )

        for operation, payload in (("rename", {"title": title + "-renamed"}), ("workspace", {"cwd": str(Path("/tmp").resolve())})):
            report.rpc(f"session.mutate({operation})", lambda: mutate(operation, payload))
        for method in ("session.stats", "session.context_breakdown"):
            report.rpc(method, lambda: gateway.call(method, session_id=sid), describe_counts)
        try:
            result = gateway.call("session.steer")
            report.add("session.steer({})", "方法存在", f"字段 {fields(result)}；仅空参调用", conclusion="U6")
        except RpcError as exc:
            exists = exc.code != -32601
            report.add("session.steer({})", "方法存在" if exists else "方法不存在",
                       f"{error_summary(exc)}；仅空参调用", conclusion="U6", failed=not exists)
    finally:
        report.rpc("session.mutate(delete) · 清理临时会话", lambda: mutate("delete", {}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-session-id", default=OLD_SESSION, help="旧会话 ID，仅执行 resume")
    parser.add_argument("--report", type=Path, default=REPORT)
    args = parser.parse_args()
    report = Report()
    try:
        with attach(report) as gateway:
            try:
                probe_temporary(gateway, report, args.old_session_id)
            except Exception as exc:
                report.add("临时会话探测", "失败", error_summary(exc), failed=True)
            old = report.rpc("旧会话 session.resume", lambda: gateway.call(
                "session.resume", session_id=args.old_session_id, omit_messages=True,
            ), describe_resume, conclusion="U1")
            report.conclusions["U1"] += "。未发消息，仅验证 resume。"
            if old is not None:
                report.conclusions["U1"] += f" 会话 ID：`{args.old_session_id}`。"
    except Exception as exc:
        report.add("canonical WebSocket", "失败", error_summary(exc), failed=True)

    u4 = [f"{name}：{outcome}，{output}" for name, outcome, output in report.rows if
          name.startswith(("session.mutate(", "session.stats", "session.context_breakdown"))]
    if u4:
        report.conclusions["U4"] = "；".join(u4)
    probe_control(report)
    markdown = report.render()
    args.report.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    return int(report.failed)


if __name__ == "__main__":
    raise SystemExit(main())
