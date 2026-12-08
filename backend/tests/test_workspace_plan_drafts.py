"""Drafts are text suggestions, not a second dispatch plane. No external model is needed for these tests."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.dev_workspaces import plan_drafts as planner, service
from app.dev_workspaces.models import Checkout
from app.fleet.hub import ALLOWED_CLIENT_COMMANDS, fleet_hub
from app.orch.models import OrchDispatch, OrchDispatchCommand, OrchRun, OrchTask
from test_chat_ingest import _register_node, database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import register
from test_dev_workspaces import PROJECTS, WORKSPACES, core, post  # noqa: F401


GOAL = "设计任务依赖的界面"
READY = {"provider": "hermes", "status": "ready", "capabilities": [planner.CAPABILITY]}
EXECUTOR = {"provider": "opencode", "status": "ready", "capabilities": ["orch.worktree.v1", "orch.dispatch.v2"]}
NULL_PICK = {"nodeId": None, "provider": None, "model": None}


def task(key="test", **fields):
    return {"id": key, "title": "接口契约", "description": "列出必要字段", "dependsOn": [],
            "acceptanceCriteria": ["测试覆盖依赖环"], "recommendation": NULL_PICK, **fields}


def envelope(result, rpc="test"):
    return {"type": "WorkspacePlanDraftResult", "_rpcId": rpc, "result": result}


@pytest.fixture
def setup(core, users):
    owner, _ = users
    node, auth = _register_node(core, owner)
    project = post(core, PROJECTS, owner, {"repoKey": "internal-name", "name": "Internal project",
                                          "defaultBaseRef": "refs/heads/main", "allowedNodeIds": [node["id"]]})
    ws = post(core, WORKSPACES, owner, {"clientKey": "private-key", "name": "Secret workspace name",
                                        "projectId": project["id"], "desiredNodeId": node["id"]})
    return f"{WORKSPACES}/{ws['id']}/plan-drafts", owner, auth, node["id"], ws["id"]


def hello(node, auth, adapters):
    node.send_json({"type": "auth", "token": auth["Authorization"].split()[1],
                    "hello": {"allowedRoots": ["/never/forward/me"], "adapters": adapters}})
    assert node.receive_json()["type"] == "NodeReady"


def test_http_to_authenticated_node_rpc_no_write_and_no_execution(core, setup, database):
    path, owner, auth, node_id, _ = setup
    assert "workspace.plan_draft" not in ALLOWED_CLIENT_COMMANDS
    with core.websocket_connect("/ws/fleet/node") as node, ThreadPoolExecutor() as pool:
        hello(node, auth, [READY, EXECUTOR, {"provider": "mock", "capabilities": ["untrusted"]}])
        pending = pool.submit(core.post, path, headers=owner, json={"goal": " " + GOAL + " "})
        frame = node.receive_json()
        rpc = frame.pop("_rpcId")
        assert frame == {"type": "workspace.plan_draft", "provider": "hermes", "goal": GOAL,
                         "candidates": [{"nodeId": node_id, "provider": "opencode", "models": []}]}
        assert core.post(path, headers=owner, json={"goal": GOAL}).status_code == 429
        result = {"ok": True, "tasks": [task(recommendation={"nodeId": node_id, "provider": "opencode", "model": None}),
                                        task("review", dependsOn=["test"])]}
        # The wrong event type or a different rpc ID never completes the waiting draft.
        node.send_json({"type": "SessionReplayResult", "_rpcId": rpc, "result": envelope({"ok": False, "code": "invalid_plan"}, rpc)})
        node.send_json(envelope({"ok": False, "code": "invalid_plan"}, str(uuid4())))
        node.send_json(envelope(result, rpc))
        response = pending.result(timeout=5)
        assert response.status_code == 200, response.text
        assert response.json() == {"tasks": result["tasks"]}
        assert response.headers["Cache-Control"] == "no-store"
    with database() as db:
        for model in (OrchRun, OrchTask, OrchDispatch, OrchDispatchCommand, Checkout):
            assert db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("adapters", [None, [], [{"provider": "hermes", "capabilities": [planner.CAPABILITY]}],
                                     [READY | {"status": "error"}], [READY, READY], [EXECUTOR]])
def test_never_falls_back_to_chat_or_an_offline_report(core, setup, adapters, monkeypatch):
    path, owner, auth, _, _ = setup
    rpc = AsyncMock()
    monkeypatch.setattr(fleet_hub, "call_node_rpc", rpc)
    if adapters is None:
        reply = core.post(path, headers=owner, json={"goal": GOAL})
    else:
        with core.websocket_connect("/ws/fleet/node") as node:
            hello(node, auth, adapters)
            reply = core.post(path, headers=owner, json={"goal": GOAL})
    assert reply.status_code == 503 and reply.json()["detail"] == "planner_unavailable"
    rpc.assert_not_awaited()


def test_auth_scope_archive_and_no_extra_context(core, users, setup, monkeypatch):
    path, owner, auth, _, ws = setup
    rpc = AsyncMock()
    monkeypatch.setattr(fleet_hub, "call_node_rpc", rpc)
    for headers, expected in [({}, 401), (users[1], 404), (auth, 401)]:
        assert core.post(path, headers=headers, json={"goal": GOAL}).status_code == expected
    for payload in [{"goal": GOAL, "nodeId": str(uuid4())}, {"goal": GOAL, "messages": []},
                    {"goal": " "}, {"goal": "read C:\\private\\id"}, {"goal": "copy sk-secretabcdef"},
                    {"goal": "read /etc/passwd"}, {"goal": "token: rawcredential"},
                    {"goal": "请勿发送nc_live_privateabcdefgh"}, {"goal": "Authorization: rawcredential"},
                    {"goal": "Basic dXNlcjpwYXNzd29yZA=="}, {"goal": "a" * 2001}, {"goal": GOAL + "\u202e"}, {"goal": GOAL + "\x00"}]:
        reply = core.post(path, headers=owner, json=payload)
        assert reply.status_code == 422, reply.text
        assert "rawcredential" not in reply.text and "secretabcdef" not in reply.text
    post(core, f"{WORKSPACES}/{ws}/archive", owner, {"expectedGeneration": 1}, expected=200)
    assert core.post(path, headers=owner, json={"goal": GOAL}).json()["detail"] == "workspace_archived"
    rpc.assert_not_awaited()


def test_workspace_archived_while_model_is_running(core, setup):
    path, owner, auth, _, ws = setup
    with core.websocket_connect("/ws/fleet/node") as node, ThreadPoolExecutor() as pool:
        hello(node, auth, [READY])
        pending = pool.submit(core.post, path, headers=owner, json={"goal": GOAL})
        frame = node.receive_json()
        post(core, f"{WORKSPACES}/{ws}/archive", owner, {"expectedGeneration": 1}, expected=200)
        node.send_json(envelope({"ok": True, "tasks": [task()]}, frame["_rpcId"]))
        response = pending.result(timeout=5)
        assert response.status_code == 409 and response.json()["detail"] == "workspace_archived"


@pytest.mark.parametrize("tasks", [
    [], [task()] * 13, [task()] * 2, [task(id="constructor")], [task(id="prototype")], [task(id="bad id")],
    [task(dependsOn=["missing"])], [task(dependsOn=["test"])],
    [task(dependsOn=["review"]), task("review", dependsOn=["test"])],
    [task(), task("review", dependsOn=["test", "test"])], [task(acceptanceCriteria=[])],
    [task(acceptanceCriteria=["a" * 241])], [task(acceptanceCriteria=["Bearer top-secret"])],
    [task(cwd="sensitive")], [task(description="follow https://example.test/private")],
    [task(description="Inspect \\server\\share")], [task(title="a" * 161)], [task(id=7)],
    [task(recommendation=NULL_PICK | {"model": "invented"})], [task(recommendation=NULL_PICK | {"provider": "codex"})],
    [task(recommendation=NULL_PICK | {"nodeId": str(uuid4()), "provider": "codex"})],
])
def test_model_data_must_be_bounded_safe_acyclic_and_authorized(tasks):
    with pytest.raises(service.RegistryError, match="^invalid_plan$"):
        planner.parse_reply(envelope({"ok": True, "tasks": tasks}), [])


@pytest.mark.parametrize(("reply", "code"), [
    (envelope({"ok": False, "code": "planner_busy"}), "planner_busy"),
    (envelope({"ok": False, "code": "planner_unavailable"}), "planner_unavailable"),
    (envelope({"ok": False, "code": "planner_timeout"}), "planner_timeout"),
    (envelope({"ok": False, "code": {"secret": "never expose me"}}), "invalid_plan"),
    (envelope({"ok": 1, "tasks": [task()]}), "invalid_plan"),
    (envelope({"ok": True, "tasks": [task()], "stdout": "never expose me"}), "invalid_plan"),
    ({"ok": False, "code": "rpc_timeout", "error": "never expose me"}, "planner_timeout"),
    ({"ok": False, "code": "node_disconnected"}, "planner_unavailable"),
])
def test_reply_errors_are_fixed_public_codes(reply, code):
    with pytest.raises(service.RegistryError, match=f"^{code}$"):
        planner.parse_reply(reply, [])


def test_multiline_and_fullwidth_input_is_normalized_before_inference():
    assert planner.sanitize_goal(" 改进：\r\n测试\t依赖 ") == "改进: 测试 依赖"
    for goal in ("访问 ／private／key", "ｔｏｋｅｎ：private", "ｎｄ＿ｌｉｖｅ＿private12345"):
        with pytest.raises(service.RegistryError, match="planner_goal_unsafe"):
            planner.sanitize_goal(goal)


def test_deadline_releases_slot_and_delayed_receipt_cannot_complete_retry(core, setup, monkeypatch):
    path, owner, auth, _, _ = setup
    with core.websocket_connect("/ws/fleet/node") as node, ThreadPoolExecutor() as pool:
        hello(node, auth, [READY])
        monkeypatch.setattr(planner, "TIMEOUT_SECONDS", 0.1)
        pending = pool.submit(core.post, path, headers=owner, json={"goal": GOAL})
        expired = node.receive_json()["_rpcId"]
        assert pending.result(timeout=3).json()["detail"] == "planner_timeout"
        monkeypatch.setattr(planner, "TIMEOUT_SECONDS", 3)
        retry = pool.submit(core.post, path, headers=owner, json={"goal": GOAL})
        fresh = node.receive_json()["_rpcId"]
        assert fresh != expired
        node.send_json(envelope({"ok": False, "code": "invalid_plan"}, expired))
        node.send_json(envelope({"ok": True, "tasks": [task()]}, fresh))
        assert retry.result(timeout=3).status_code == 200


def test_capability_withdrawal_during_rpc_invalidates_recommendation(core, setup):
    path, owner, auth, node_id, _ = setup
    with core.websocket_connect("/ws/fleet/node") as node, ThreadPoolExecutor() as pool:
        hello(node, auth, [READY, EXECUTOR])
        pending = pool.submit(core.post, path, headers=owner, json={"goal": GOAL})
        rpc = node.receive_json()["_rpcId"]
        node.send_json({"type": "NodeHeartbeat", "adapters": [READY]})
        node.send_json(envelope({"ok": True, "tasks": [task(recommendation={
            "nodeId": node_id, "provider": "opencode", "model": None,
        })]}, rpc))
        assert pending.result(timeout=5).json()["detail"] == "invalid_plan"


def test_postgres_private_draft_releases_connection_and_rechecks_scope(postgres_client, postgres_sessions):
    api = postgres_client
    owner, stranger = register(api, "planner_pg_owner"), register(api, "planner_pg_other")
    node_info, auth = _register_node(api, owner)
    project = post(api, PROJECTS, owner, {"repoKey": "plan", "name": "Private", "defaultBaseRef": "main"})
    ws = post(api, WORKSPACES, owner, {"clientKey": "plan", "name": "Private", "projectId": project["id"],
                                        "desiredNodeId": node_info["id"]})
    path = f"{WORKSPACES}/{ws['id']}/plan-drafts"
    with api.websocket_connect("/ws/fleet/node") as node, ThreadPoolExecutor() as pool:
        hello(node, auth, [READY])
        pending = pool.submit(api.post, path, headers=owner, json={"goal": GOAL})
        rpc = node.receive_json()["_rpcId"]
        # This pool has only one connection. REST must release it while awaiting the model.
        assert api.post(path, headers=stranger, json={"goal": GOAL}).status_code == 404
        post(api, f"{WORKSPACES}/{ws['id']}/archive", owner, {"expectedGeneration": 1}, expected=200)
        node.send_json(envelope({"ok": True, "tasks": [task()]}, rpc))
        assert pending.result(timeout=5).status_code == 409
