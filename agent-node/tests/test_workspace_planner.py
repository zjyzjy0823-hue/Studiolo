import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_node import hermes_planner_worker as worker
from agent_node.config import NodeConfig, load_hermes_planner_home
from agent_node.daemon import AgentNodeDaemon
from agent_node.workspace_planner import CAPABILITY, WorkspacePlanner, validate_plan

NODE = "d2d8893f-88fc-4793-978e-fb7b36ee3102"
RPC = "32beb10d-7021-49cb-a351-be04ab69b825"
KEY = "fixture-not-an-account-000"
CANDIDATES = [{"nodeId": NODE, "provider": "codex", "models": []}]
FRAME = {"type": "workspace.plan_draft", "provider": "hermes", "_rpcId": RPC,
         "goal": "把搜索拆成可验收的任务", "candidates": CANDIDATES}
T = {"id": "search", "title": "定义搜索范围", "description": "列出要支持的查询情形。", "dependsOn": [],
     "acceptanceCriteria": ["覆盖空查询"], "recommendation": {"nodeId": NODE, "provider": "codex", "model": None}}
OUT = json.dumps({"tasks": [T]}).encode()


def profile(tmp):
    home = tmp / "studiolo-planner"
    home.mkdir(mode=0o700)
    env = home / ".env"
    env.write_text("OPENCODE_GO_API_KEY=" + KEY + "\n")
    env.chmod(0o600)
    return home


def cfg(tmp, home=None):
    return NodeConfig("http://127.0.0.1:9000", "node-credential-not-forwarded", (tmp / "project",),
                      hermes_planner_home=home)


def test_profile_opt_in_only_and_no_config_override(tmp_path):
    home = profile(tmp_path)
    roots = cfg(tmp_path).allowed_roots
    for options in (None, {}, {"enabled": "true", "profileHome": str(home)},
                    {"enabled": True, "profileHome": "."},
                    {"enabled": True, "profileHome": str(home), "baseUrl": "http://localhost"},
                    {"enabled": True, "profileHome": str(home.parent)}):
        assert load_hermes_planner_home(options, roots) is None
    options = {"enabled": True, "profileHome": str(home)}
    assert load_hermes_planner_home(options, (tmp_path,)) is None
    assert load_hermes_planner_home(options, (home / "nested",)) is None
    assert load_hermes_planner_home(options, roots) == home
    assert asyncio.run(WorkspacePlanner(cfg(tmp_path)).available()) is False


@pytest.mark.skipif(os.name != "posix", reason="isolated planner currently supports POSIX nodes")
def test_real_isolated_worker_probe_only_synthetic_no_network(tmp_path, monkeypatch):
    p = WorkspacePlanner(cfg(tmp_path, profile(tmp_path)))
    # Probes only check the one private profile file. No env/agent fallback.
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "should-never-be-read")
    assert asyncio.run(p.available())
    path = p.config.hermes_planner_home / ".env"
    path.write_text("export OPENCODE_GO_API_KEY=$(uname)\n")
    assert not asyncio.run(p.available())
    path.write_text("OPENCODE_GO_API_KEY=" + KEY + "\nEXTRA=unnecessary")
    assert not asyncio.run(p.available())
    path.unlink()
    assert not asyncio.run(p.available())
    assert asyncio.run(p.draft(FRAME, NODE)) == {"ok": False, "code": "planner_unavailable"}


@pytest.mark.skipif(os.name != "posix", reason="Unix file/link permissions")
def test_profile_refuses_shared_file_and_link(tmp_path):
    home = profile(tmp_path)
    path = home / ".env"
    path.chmod(0o644)
    with pytest.raises(ValueError):
        worker.read_key(home)
    path.chmod(0o600)
    path.rename(home / "linked")
    path.symlink_to(home / "linked")
    with pytest.raises(ValueError):
        worker.read_key(home)


def test_fixed_raw_inference_no_tools_or_history_no_reuse(monkeypatch):
    https = MagicMock()
    conn = https.return_value
    reply = conn.getresponse.return_value
    reply.status = 200
    msg = {"role": "assistant", "content": OUT.decode(), "reasoning_content": "never forward"}
    def respond():
        reply.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": msg}]}).encode()
    respond()
    monkeypatch.setattr(worker.http.client, "HTTPSConnection", https)
    payload = {"goal": FRAME["goal"], "candidates": CANDIDATES}
    for _ in range(2):
        assert worker.infer(KEY, payload) == OUT.decode()
    assert https.call_args.args == ("opencode.ai",)
    sent = conn.request.call_args
    assert sent.args == ("POST", "/zen/go/v1/chat/completions")
    body = json.loads(sent.kwargs["body"])
    assert set(body) == {"model", "messages", "max_tokens", "stream"}
    assert body["model"] == "deepseek-v4.1-flash" and not body["stream"]
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert json.loads(body["messages"][1]["content"]) == payload
    assert KEY.encode() not in sent.kwargs["body"]
    assert len({c.kwargs["headers"]["x-opencode-session"] for c in conn.request.call_args_list}) == 2
    msg["tool_calls"] = [{"function": {"name": "terminal"}}]
    respond()
    with pytest.raises(ValueError):
        worker.infer(KEY, payload)
    reply.status = 307
    with pytest.raises(OSError):
        worker.infer(KEY, payload)


@pytest.mark.parametrize("bad", [
    {"id": "constructor"}, {"id": "prototype"}, {"title": "see /home/private"}, {"title": "C:\\foo"},
    {"title": "OPENCODE_GO_API_KEY=private"}, {"description": "Bearer sometoken"},
    {"dependsOn": ["search"]}, {"dependsOn": ["missing"]}, {"dependsOn": ["a", "a"]},
    {"tool_calls": []}, {"recommendation": {"nodeId": NODE, "provider": "hermes", "model": None}},
    {"recommendation": {"nodeId": None, "provider": "codex", "model": "free-choice"}},
    {"acceptanceCriteria": []}, {"acceptanceCriteria": ["x" * 241]},
])
def test_model_output_is_untrusted(bad):
    with pytest.raises(ValueError):
        validate_plan(json.dumps({"tasks": [{**T, **bad}]}).encode(), CANDIDATES)


def test_dag_strict_json(tmp_path):
    t2 = dict(T, id="verify", dependsOn=["search"], recommendation={"nodeId": None,"provider": None,"model": None})
    assert validate_plan(json.dumps({"tasks": [t2,T]}).encode(), CANDIDATES) == [t2,T]
    for raw in (OUT.replace(b'"tasks":', b'"tasks":null,"tasks":'), OUT + b"\ntrailing",
                json.dumps({"tasks": [t2,dict(T,dependsOn=["verify"])]}).encode(), b"["*60000):
        with pytest.raises((ValueError, RecursionError)):
            validate_plan(raw, CANDIDATES)


@pytest.mark.skipif(os.name != "posix", reason="isolated planner currently supports POSIX nodes")
def test_rpc_validated_only_private_and_bound(tmp_path):
    d = AgentNodeDaemon(cfg(tmp_path, profile(tmp_path)), adapters={}, staging_dir=tmp_path)
    ws = SimpleNamespace(send=AsyncMock())
    d._planner_connection = (ws,NODE)
    d.workspace_planner._run = AsyncMock(return_value=(0, OUT))
    d._send_ws = AsyncMock(side_effect=AssertionError("RPC must bypass session log"))
    async def run():
        await d.handle_command(ws, dict(FRAME,_clientConnId="c"),node_id=NODE)
        await d.handle_command(ws, dict(FRAME,requestId="r"),node_id=NODE)
        await d.handle_command(ws, FRAME,node_id="different")
        await d.handle_command(SimpleNamespace(send=AsyncMock()),FRAME,node_id=NODE)
        d.workspace_planner._run.assert_not_called()
        for frame in (dict(FRAME, cwd="/private"), dict(FRAME, goal="请读取 ~/.hermes"),
                      dict(FRAME, candidates=[dict(CANDIDATES[0],token=KEY)]),
                      dict(FRAME, candidates=[dict(CANDIDATES[0],nodeId=RPC)])):
            await d.handle_command(ws, frame,node_id=NODE)
            assert json.loads(ws.send.call_args.args[0])["result"] == {"ok":False,"code":"invalid_plan"}
        d.workspace_planner._run.assert_not_called()
        await d.handle_command(ws,FRAME,node_id=NODE)
        assert json.loads(ws.send.call_args.args[0]) == {
            "type":"WorkspacePlanDraftResult","_rpcId":RPC,"result":{"ok":True,"tasks":[T]}}
        assert json.loads(d.workspace_planner._run.call_args.args[2]) == {"goal":FRAME["goal"],"candidates":CANDIDATES}
    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="isolated planner currently supports POSIX nodes")
def test_timeout_busy_and_cancellation_release(tmp_path):
    p = WorkspacePlanner(cfg(tmp_path, profile(tmp_path)))
    async def run():
        started = asyncio.Event()
        async def pending(*args):
            started.set()
            await asyncio.Future()
        p._run = pending
        active = asyncio.create_task(p.draft(FRAME,NODE))
        await started.wait()
        assert (await p.draft(FRAME,NODE))["code"] == "planner_busy"
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        for error,code in ((TimeoutError(),"planner_timeout"),(OSError(KEY),"planner_unavailable")):
            p._run = AsyncMock(side_effect=error)
            assert await p.draft(FRAME,NODE) == {"ok":False,"code":code}
        p._run = AsyncMock(return_value=(0,OUT))
        assert (await p.draft(FRAME,NODE))["ok"]
    asyncio.run(run())


def test_capability_never_comes_from_an_adapter(tmp_path):
    probe = SimpleNamespace(provider="hermes",status="ready",version="test",capabilities=(CAPABILITY,))
    adapter = MagicMock()
    adapter.probe = AsyncMock(return_value=probe)
    d = AgentNodeDaemon(cfg(tmp_path),adapters={"hermes":adapter},staging_dir=tmp_path)
    assert CAPABILITY not in asyncio.run(d.probe_adapters())[0]["capabilities"]
    d.workspace_planner.available = AsyncMock(return_value=True)
    assert asyncio.run(d.probe_adapters())[0]["capabilities"].count(CAPABILITY) == 1
    probe.status = "unavailable"
    assert CAPABILITY not in asyncio.run(d.probe_adapters())[0]["capabilities"]


def test_multiline_goal_and_task_description(tmp_path):
    from agent_node.workspace_planner import _input
    goal = "定义输入\n覆盖空查询"
    assert _input(dict(FRAME, goal=goal), NODE)["goal"] == goal
    task = dict(T, description=goal)
    assert validate_plan(json.dumps({"tasks": [task]}).encode(), CANDIDATES) == [task]


def test_unsupported_acl_platform_fails_closed(tmp_path, monkeypatch):
    from agent_node import workspace_planner
    home = profile(tmp_path)
    p = WorkspacePlanner(cfg(tmp_path, home))
    monkeypatch.setattr(workspace_planner, "os", SimpleNamespace(name="nt"))
    assert not asyncio.run(p.available())
    assert asyncio.run(p.draft(FRAME, NODE)) == {"ok": False, "code": "planner_unavailable"}
