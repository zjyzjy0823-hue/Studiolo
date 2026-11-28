import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shlex
import sys

import pytest

from agent_node.adapters.acp_support import (
    extract_diff_content,
    normalize_tool_update,
    normalize_usage,
    parse_version,
    version_at_least,
)
from agent_node.adapters.antigravity import AntigravityAdapter


FIXTURE = Path(__file__).parent / "fixtures" / "fake_agy_acp.py"


@pytest.fixture
def fake_agy(tmp_path):
    wrapper = tmp_path / "agy"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FIXTURE.resolve()))} "$@"\n')
    wrapper.chmod(0o755)
    log = tmp_path / "rpc.jsonl"

    @asynccontextmanager
    async def setup(**env):
        adapter = AntigravityAdapter((tmp_path,), command=str(wrapper), env={"FAKE_AGY_LOG": str(log), **env})
        try:
            yield adapter
        finally:
            await adapter.close()

    return setup, log


def records(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


async def submit(adapter, sid, text="ping", *, request_id="r1", emit=None, approve=None, **options):
    events = []

    async def collect(event):
        events.append(event)
        if emit:
            await emit(event)

    async def allow_once(*_):
        return "allow_once"

    async with asyncio.timeout(5):
        await adapter.send_prompt(session_id=sid, text=text, request_id=request_id, emit=collect,
                                  request_approval=approve or allow_once, **options)
    return events


def test_probe_missing(tmp_path):
    probe = asyncio.run(AntigravityAdapter((tmp_path,), command=str(tmp_path / "missing")).probe())
    assert probe.status == "unavailable"


@pytest.mark.parametrize(("version", "help_text", "status"), [
    ("1.4.9", "Usage: agy acp", "error"),
    ("1.5.18", "Usage: agy acp", "ready"),
    ("1.5.18", "Unknown subcommand", "unavailable"),
])
def test_probe_only_runs_version_and_help(fake_agy, version, help_text, status):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_CLI_VERSION=f"Antigravity CLI {version}", FAKE_AGY_HELP=help_text) as adapter:
            probe = await adapter.probe()
            assert probe.status == status
            assert probe.version == f"Antigravity CLI {version}"
            assert set(probe.capabilities) == {
                "chat", "history", "approval", "worktree", "models", "session-model", "session-effort", "context-usage",
                "subscription-quota",
            }

    asyncio.run(run())
    calls = records(log)
    assert [call["argv"] for call in calls] == [["--version"], ["acp", "--help"]]
    assert all(call["updatesDisabled"] == "1" for call in calls)


def test_handshake_and_streaming(fake_agy, tmp_path):
    setup, log = fake_agy
    approvals = []

    async def approve(*args):
        approvals.append(args)
        return "allow_once"

    async def run():
        async with setup(FAKE_AGY_CUSTOM_ENV="child-only") as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            events = await submit(adapter, sid, approve=approve, attachments=[
                {"fileName": "note.txt", "localPath": str(tmp_path / "note.txt")},
            ])
            assert events[0] == {"type": "Accepted", "sessionId": sid, "provider": "antigravity",
                                 "runId": "r1", "requestId": "r1", "currentModel": "gemini-4-neon",
                                 "currentEffort": "high"}
            assert events[-1]["type"] == "Completed", events[-1]
            assert "".join(e["text"] for e in events if e["type"] == "TextDelta") == "hello world"
            assert next(e["text"] for e in events if e["type"] == "ThoughtDelta") == "thinking"
            tool = next(e for e in events if e["type"] == "ToolCall")
            assert (tool["callId"], tool["name"], tool["toolKind"], tool["input"]) == (
                "call-execute", "run_command", "execute", {"CommandLine": "ls"},
            )
            updates = [e for e in events if e["type"] == "ToolCallUpdate"]
            assert [(e["callId"], e["status"]) for e in updates] == [
                ("call-execute", "running"), ("call-execute", "completed"),
                ("call-edit", "running"), ("call-edit", "completed"),
            ]
            assert updates[1]["name"] == "run_command" and updates[1]["output"] == "listed files"
            assert updates[-1]["detail"] == updates[-1]["output"] == "new text"
            assert updates[-1]["locations"] == [{"path": "note.txt"}]
            usage = next(e for e in events if e["type"] == "TokenUsage")
            assert (usage["inputTokens"], usage["cachedInputTokens"], usage["outputTokens"],
                    usage["reasoningTokens"], usage["totalTokens"], usage["scope"], usage["source"]) == (
                14, 4, 5, 3, 19, "turn", "exact",
            )
            context = next(e for e in events if e["type"] == "ContextUsage")["contextUsage"]
            assert context == {"usedTokens": 32, "capacityTokens": 1048576, "source": "reported"}
            assert await adapter.get_context_usage(session_id=sid) == context
            assert await adapter.get_history(session_id=sid) == [
                {"role": "user", "text": "ping"}, {"role": "assistant", "text": "hello world"},
            ]
            assert approvals == [(sid, "call-execute", "ls", "high")]

    asyncio.run(run())
    launch, initialize, new, prompt, response = records(log)
    assert launch == {"argv": ["acp"], "updatesDisabled": "1", "customEnv": "child-only", "cwd": str(tmp_path)}
    assert initialize["method"] == "initialize"
    assert initialize["params"] == {
        "protocolVersion": 1, "clientInfo": {"name": "studiolo", "version": "0.9.14"},
        "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": False}, "terminal": False},
    }
    assert new["params"] == {"cwd": str(tmp_path), "mcpServers": []}
    assert str(tmp_path / "note.txt") in prompt["params"]["prompt"][0]["text"]
    assert response["result"] == {"outcome": {"outcome": "selected", "optionId": "yes"}}


def test_launch_options_and_minimum_version(fake_agy, tmp_path):
    _, log = fake_agy
    command = str(tmp_path / "agy")

    async def run():
        adapter = AntigravityAdapter(
            (tmp_path,), command=command, args=["--disable-telemetry"], geminiDir="/example/gemini",
            appDataDir="/example/app", clientInfo={"name": "fixture", "version": "2"}, minVersion="1.5.19",
            dangerouslySkipPermissions=True, env={"FAKE_AGY_LOG": str(log)},
        )
        try:
            events = await submit(adapter, "existing")
            assert [(e["type"], e["code"]) for e in events] == [("Failed", "agy_version_unsupported")]
        finally:
            await adapter.close()

    asyncio.run(run())
    launch, initialize = records(log)
    assert launch["argv"] == ["acp", "--disable-telemetry", "--gemini-dir", "/example/gemini",
                              "--app-data-dir", "/example/app", "--dangerously-skip-permissions"]
    assert initialize["params"]["clientInfo"] == {"name": "fixture", "version": "2"}


@pytest.mark.parametrize("stop_reason", ["cancelled", "canceled"])
def test_cancel_keeps_other_session_running(fake_agy, tmp_path, stop_reason):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_STOP_REASON=stop_reason) as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            other = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            streaming = asyncio.Event()

            async def emitted(event):
                if event["type"] == "TextDelta":
                    streaming.set()

            async with asyncio.TaskGroup() as tasks:
                first = tasks.create_task(submit(adapter, sid, "wait", emit=emitted))
                await asyncio.wait_for(streaming.wait(), 3)
                with pytest.raises(ValueError, match="当前会话已有任务运行中"):
                    await submit(adapter, sid, request_id="duplicate")
                await adapter.cancel(session_id=sid, run_id="another-run")
                second = await asyncio.wait_for(submit(adapter, other, request_id="r2"), 3)
                assert second[-1]["type"] == "Completed"
                assert not first.done()
                await adapter.cancel(session_id=sid, run_id="r1")
                events = await asyncio.wait_for(first, 3)
            assert (events[-1]["type"], events[-1]["code"]) == ("Failed", "cancelled")

    asyncio.run(run())
    cancels = [r for r in records(log) if r.get("method") == "session/cancel"]
    assert len(cancels) == 1 and cancels[0]["params"] == {"sessionId": "fake-session-1"}


def test_prompt_size_uses_utf8_and_attachments(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            await submit(adapter, sid, "a" * (128 * 1024))
            with pytest.raises(ValueError, match="^agy_prompt_too_large$"):
                await submit(adapter, sid, "测" * (128 * 1024 // 3 + 1))
            with pytest.raises(ValueError, match="^agy_prompt_too_large$"):
                await submit(adapter, sid, "a" * (128 * 1024), attachments=[{"artifactId": "artifact"}])

    asyncio.run(run())
    assert [r.get("method") for r in records(log)].count("session/prompt") == 1


def test_process_crash_rebuilds_and_resumes(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            old = await adapter._ensure_acp()
            events = await asyncio.wait_for(submit(adapter, sid, "crash"), 3)
            assert (events[-1]["type"], events[-1]["code"]) == ("Failed", "agy_process_closed")
            new = await adapter._ensure_acp()
            assert new is not old and new.is_alive()
            assert adapter._loaded_sessions == set()
            assert (await submit(adapter, sid))[-1]["type"] == "Completed"

    asyncio.run(run())
    methods = [r.get("method") for r in records(log) if "method" in r]
    assert methods[:6] == ["initialize", "session/new", "session/prompt", "initialize",
                           "session/resume", "session/prompt"]


def test_pagination_filtered_roots_and_load_replay(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            assert [row["sessionId"] for row in await adapter.list_sessions(page=2, limit=1)] == ["listed-2"]
            assert await adapter.get_history(session_id="listed-2", limit=1) == [
                {"role": "assistant", "text": "earlier answer"},
            ]
            await adapter.open_session(cwd=str(tmp_path), session_id="listed-1")
            assert await adapter.get_history(session_id="listed-1") == [
                {"role": "user", "text": "earlier question"}, {"role": "assistant", "text": "earlier answer"},
            ]
        async with setup(FAKE_AGY_LIST_SECOND_CWD=f"{tmp_path}-outside") as adapter:
            assert [row["sessionId"] for row in await adapter.list_sessions()] == ["listed-1"]
            assert await adapter.get_history(session_id="listed-2") == []

    asyncio.run(run())
    methods = [r for r in records(log) if r.get("method") == "session/load"]
    assert [r["params"]["sessionId"] for r in methods] == ["listed-2", "listed-1"]


def test_missing_optional_capabilities_degrade(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_CAPABILITIES="resume") as adapter:
            assert await adapter.list_sessions() == []
            sid = (await adapter.open_session(cwd=str(tmp_path), session_id="existing"))["sessionId"]
            assert await adapter.get_history(session_id=sid) == []
            assert (await submit(adapter, sid))[-1]["type"] == "Completed"

    asyncio.run(run())
    methods = {r.get("method") for r in records(log)}
    assert "session/resume" in methods
    assert {"session/list", "session/load"}.isdisjoint(methods)


@pytest.mark.parametrize(("prompt", "code"), [
    ("auth", "agy_auth_required"), ("quota", "agy_quota_exhausted"), ("rpc-error", "agy_error"),
])
def test_prompt_rpc_error_codes(fake_agy, tmp_path, prompt, code):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            events = await submit(adapter, sid, prompt)
            assert [(event["type"], event.get("code")) for event in events] == [("Accepted", None), ("Failed", code)]

    asyncio.run(run())
    assert [r.get("method") for r in records(log)].count("session/prompt") == 1


def test_interaction_permission_is_never_automatically_approved(fake_agy, tmp_path):
    setup, log = fake_agy

    approvals = []

    async def approve(*args):
        approvals.append(args)
        return "allow_once"

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]

            async def cancel_form(event):
                if event["type"] == "FormRequest":
                    await adapter.reply_form(session_id=sid, form_id=event["formId"], cancel=True)

            await submit(adapter, sid, "interaction", approve=approve, emit=cancel_form)

    asyncio.run(run())
    assert approvals == []
    assert records(log)[-1]["result"] == {"outcome": {"outcome": "cancelled"}}


def test_normalize_versions_usage_and_tool_content():
    assert parse_version("agy v1.5.18 (stable)") == (1, 5, 18)
    assert parse_version("invalid") == ()
    assert version_at_least((1, 5, 10), "1.5.2")
    assert not version_at_least("1.5", "1.5.1")
    assert version_at_least("1.5", "1.5.0")
    raw = {"inputTokens": 10, "cachedReadTokens": 4, "outputTokens": 5,
           "cachedWriteTokens": 2, "thoughtTokens": 3}
    assert normalize_usage(raw) == {"inputTokens": 14, "cachedInputTokens": 4, "outputTokens": 5,
                                    "reasoningTokens": 3, "totalTokens": 19}
    assert normalize_usage({**raw, "totalTokens": 20})["totalTokens"] == 20
    assert extract_diff_content([{"type": "diff", "newText": ""}]) == ""
    assert normalize_tool_update({"status": "error", "content": [
        {"type": "content", "content": {"type": "text", "text": "oops"}},
    ]})["output"] == "oops"
