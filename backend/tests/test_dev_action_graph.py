"""Exercise the human entry points; Node reports pass through the fenced worker API."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.dev_workspaces import action_graph as graph
from app.dev_workspaces.models import WorkspaceGraph, WorkspaceGraphRun
from app.dev_workspaces.service import RegistryError
from app.orch.models import OrchDispatch, OrchRun
from app.tenancy import workspace_scope
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_inbox import BASE as INBOX, spec
from test_orch import create, orch_client, owner, register, sessions  # noqa: F401
from test_orch_dispatch import BASE_SHA, hub, node, report  # noqa: F401
from test_orch_outbox import command, outbox, prepare, start  # noqa: F401
from test_orch_workspace_binding import DEV, binding_reply, registry, task_input


def editable(**kwargs):
    return {"id": str(uuid4()), "title": "First", "prompt": "Check the build", "agentProvider": "hermes", **kwargs}


def updated(client, auth, workspace, nodes, rev=0, gen=1):
    return client.put(f"{DEV}/workspaces/{workspace['id']}/graph", headers=auth,
                      json={"generation": gen, "expectedRevision": rev, "nodes": nodes})


def read(client, auth, ws, gen=1):
    return client.get(f"{DEV}/workspaces/{ws['id']}/graph", headers=auth, params={"generation": gen})


def test_persistence_conflict_validation_isolation_and_history(orch_client, owner, node, sessions):
    c = orch_client
    ws = registry(c, owner, node[0])
    a = editable(acceptanceCriteria=["tests pass"])
    b = editable(title="Review", dependsOn=[a["id"]])
    assert read(c, owner, ws).json()["revision"] == 0
    put = updated(c, owner, ws, [a, b])
    assert put.status_code == 200, put.text
    fresh = read(c, owner, ws)
    assert fresh.headers["cache-control"] == "no-store" and fresh.json() == put.json()
    first, second = fresh.json()["nodes"]
    assert first["state"] == "draft" and first["attempts"] == [] and second["dependsOn"] == [a["id"]]
    assert updated(c, owner, ws, [b], rev=1).status_code == 422
    assert updated(c, owner, ws, [a, a], rev=1).status_code == 422
    assert updated(c, owner, ws, [a | {"dependsOn":[b["id"]]}, b], rev=1).status_code == 422
    assert updated(c, owner, ws, [a | {"state":"succeeded"}], rev=1).status_code == 422
    assert updated(c, owner, ws, [a | {"sourceTicketId": str(uuid4())}], rev=1).status_code == 404
    assert updated(c, owner, ws, [a], rev=0).status_code == 409
    assert updated(c, owner, ws, [a | {"title":"Revised"}], rev=1).json()["revision"] == 2
    stranger = register(c, "graph_foreign")
    assert read(c, stranger, ws).status_code == updated(c, stranger, ws, [a]).status_code == 404
    assert read(c, owner, ws, gen=2).status_code == 404
    renewed = c.post(f"{DEV}/workspaces/{ws['id']}/renew", headers=owner, json={
        "expectedGeneration": 1, "desiredNodeId": node[0], "desiredBaseSha": "b"*40})
    assert renewed.status_code == 200, renewed.text
    assert read(c, owner, ws).json()["revision"] == 2
    assert read(c, owner, ws, gen=2).json()["nodes"] == []
    assert updated(c, owner, ws, [a], rev=2).status_code == 409
    assert c.post(f"{DEV}/workspaces/{ws['id']}/archive", headers=owner, json={"expectedGeneration":2}).status_code == 200
    assert updated(c, owner, ws, [a], gen=2).status_code == 409
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 0


def test_receipts_are_linked_to_exact_confirmation_only(orch_client, owner, node, sessions, hub, outbox, monkeypatch):
    c = orch_client
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, dev_inbox_enabled=True))
    ws = registry(c, owner, node[0])
    stranger = register(c, "foreign_graph_ticket")
    other = c.post(INBOX, headers=stranger, json=spec()).json()["id"]
    assert updated(c, owner, ws, [editable(sourceTicketId=other)]).status_code == 404
    ticket = c.post(INBOX, headers=owner, json=spec()).json()["id"]
    a = editable(sourceTicketId=ticket)
    b = editable(dependsOn=[a["id"]])
    assert updated(c, owner, ws, [a,b]).status_code == 200
    task = task_input(node[0], ws) | {"actionNodeId":a["id"], "graphRevision":1, "baseSha":BASE_SHA}
    def submit(key="confirm", **edits):
        return create(c, owner, [task | edits], clientRunKey=key)
    assert submit(actionNodeId=b["id"]).status_code == 409
    assert submit(graphRevision=2).status_code == 409
    assert submit(title="changed").status_code == 409
    assert submit(provider="opencode").status_code == 409
    assert submit(payload={**task["payload"], "prompt":"different"}).status_code == 409
    made = submit()
    assert made.status_code == 201, made.text
    assert submit().json()["id"] == made.json()["id"]
    assert submit(title="other").status_code == 409
    assert submit(key="another").status_code == 409
    assert submit(key="other", actionNodeId=b["id"]).status_code == 409
    assert updated(c, owner, ws, [a | {"title":"rewrite bound node"}, b], rev=1).status_code == 409
    assert updated(c, owner, ws, [], rev=1).status_code == 409
    assert updated(c, owner, ws, [a], rev=1).status_code == 200
    # Retrying the original request must still resolve after a subsequent graph edit.
    assert submit().status_code == 200
    cmd = command(sessions, made.json())
    def attempt():
        n = read(c, owner, ws).json()["nodes"][0]
        assert n["runId"] == made.json()["id"]
        assert len(n["attempts"]) == 1 and n["attempts"][0]["dispatchId"] == cmd["id"]
        return n["attempts"][0]
    def links():
        with workspace_scope(ws["workspaceId"]), sessions() as db:
            link, = graph.ticket_links(db, ws["workspaceId"], ticket)
            return link.model_dump(mode="json", by_alias=True)
    assert attempt()["state"] == "accepted" and not attempt()["receiptReceived"]
    hub.reply = binding_reply
    assert prepare(sessions, hub) == 1
    assert attempt()["state"] == "worktree_ready" and attempt()["headSha"] is None
    assert not attempt()["receiptReceived"] and attempt()["startedAt"] is None
    assert links()["attempts"] == [attempt()]
    assert start(c, node[1], cmd["id"], operationId=cmd["id"], deliveryFence=1) == {"started":True}
    assert attempt()["state"] == "running" and attempt()["startedAt"] and not attempt()["receiptReceived"]
    summary = c.get(f"{DEV}/workspaces", headers=owner).json()["items"][0]["latestRunSummary"]
    assert (summary["runId"], summary["stage"], summary["activeNodeCount"], summary["totalNodeCount"]) == (
        made.json()["id"], "running", 1, 1)
    recorded = report(c, node[1], cmd["id"], operationId=cmd["id"], deliveryFence=1)
    assert recorded.json() == {"changed":True}
    assert attempt()["state"] == "succeeded" and attempt()["receiptReceived"] and attempt()["headSha"] is None
    assert links()["runId"] == made.json()["id"] and links()["attempts"] == [attempt()]
    projected = c.get(f"{DEV}/workspaces", headers=owner).json()["items"][0]["latestRunSummary"]
    assert projected["stage"] == "succeeded" and projected["activeNodeCount"] == 0
    assert c.get(f"{DEV}/workspaces/{ws['id']}/sessions/{cmd['id']}",headers=owner).json()["dispatchId"] == cmd["id"]
    checkouts = f"{DEV}/workspaces/{ws['id']}/checkouts"
    assert c.get(checkouts, headers=owner, params={"dispatchId":str(uuid4())}).json()["items"] == []
    found, = c.get(checkouts, headers=owner, params={"dispatchId":cmd["id"]}).json()["items"]
    assert (found["id"], found["workspaceGeneration"]) == (attempt()["checkoutId"], 1)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == db.scalar(select(func.count()).select_from(OrchDispatch)) == 1


def test_rejection_and_cancellation_have_no_final_node_receipt(orch_client, owner, node, hub, sessions, outbox):
    c = orch_client
    ws = registry(c, owner, node[0])
    a,b = editable(),editable()
    assert updated(c, owner, ws, [a,b]).status_code == 200
    for row in [a,b]:
        assert create(c, owner, [task_input(node[0], ws) | {"actionNodeId":row["id"], "graphRevision":1}],
                      clientRunKey=row["id"]).status_code == 201
    first, second = read(c, owner, ws).json()["nodes"]
    assert c.post(f"/api/v1/fleet/orch/runs/{first['runId']}/cancel", headers=owner).status_code == 200
    hub.reply = lambda _: {"ok":False, "code":"worktree_source_mismatch"}
    assert prepare(sessions, hub) >= 1
    first, second = read(c, owner, ws).json()["nodes"]
    assert first["attempts"][0]["state"] == "canceled" and second["attempts"][0]["state"] == "failed"
    assert first["attempts"][0]["dispatchId"] != second["attempts"][0]["dispatchId"]
    assert first["attempts"][0]["checkoutId"] != second["attempts"][0]["checkoutId"]
    for attempt in (first["attempts"][0], second["attempts"][0]):
        assert not attempt["receiptReceived"] and attempt["headSha"] is None and attempt["startedAt"] is None


def test_legacy_bound_run_does_not_redispatch_without_a_digest(orch_client, owner, node, sessions, hub, outbox):
    c = orch_client
    ws = registry(c, owner, node[0])
    task = task_input(node[0], ws)
    run = create(c, owner, [task], clientRunKey="old-key").json()
    with sessions.begin() as db:
        db.get(OrchRun, run["id"]).create_digest = None  # existing record at migration time
    replay = create(c, owner, [task], clientRunKey="old-key")
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "legacy_run_receipt_only"
    assert c.get("/api/v1/fleet/orch/runs/" + run["id"], headers=owner).status_code == 200
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 1
        assert db.scalar(select(func.count()).select_from(OrchDispatch)) == 1


def test_two_pg_writers_and_rls(postgres_client, postgres_sessions):
    c = postgres_client
    owner, other = register(c, "pggraph_owner"), register(c, "pggraph_else")
    node = c.post("/api/v1/fleet/nodes", headers=owner, json={"name":"graph"}).json()["node"]
    foreign = c.post("/api/v1/fleet/nodes", headers=other, json={"name":"other"}).json()["node"]["workspaceId"]
    ws = registry(c, owner, node["id"])
    with postgres_sessions() as db:
        engine = create_engine(db.get_bind().url,pool_size=3)
    factory = sessionmaker(engine, expire_on_commit=False)
    gate = Barrier(2)
    def write(i):
        try:
            with workspace_scope(ws["workspaceId"]), factory.begin() as db:
                gate.wait(8)
                payload = graph.GraphUpdate.model_validate({"generation":1,"expectedRevision":0,
                                                           "nodes":[editable(title=str(i))]})
                return graph.save_graph(db,ws["workspaceId"],ws["id"],payload).revision
        except RegistryError as exc:
            return exc.code
    try:
        with ThreadPoolExecutor(2) as pool:
            assert set(pool.map(write,[1,2])) == {1,"graph_revision_conflict"}
        for tenant,count in ((ws["workspaceId"],1),(foreign,0)):
            with workspace_scope(tenant), factory.begin() as db:
                assert db.scalar(select(func.count()).select_from(WorkspaceGraph)) == count
                assert db.scalar(select(func.count()).select_from(WorkspaceGraphRun)) == 0
    finally:
        engine.dispose()


def test_pg_concurrent_double_confirmation_creates_one_operation(postgres_client, postgres_sessions, monkeypatch):
    from app.orch import service
    from app.orch.schemas import RunInput
    from app.models import User
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config,
        mode="core", orch_dispatch_enabled=True, orch_outbox_enabled=True))
    c = postgres_client
    owner = register(c, "graph_confirm_owner")
    info = c.post("/api/v1/fleet/nodes", headers=owner, json={"name":"graph"}).json()["node"]
    ws = registry(c, owner, info["id"])
    draft = editable()
    assert updated(c, owner, ws, [draft]).status_code == 200
    task = task_input(info["id"], ws) | {"actionNodeId":draft["id"], "graphRevision":1, "baseSha":BASE_SHA}
    with postgres_sessions() as db:
        user_id = db.scalar(select(User.id).where(User.username=="graph_confirm_owner"))
        engine = create_engine(db.get_bind().url,pool_size=3)
    factory = sessionmaker(engine, expire_on_commit=False)
    def race(keys):
        gate = Barrier(2)
        def call(key):
            try:
                with workspace_scope(ws["workspaceId"]), factory.begin() as db:
                    gate.wait(8)
                    run, created = service.create_run(db, ws["workspaceId"], user_id,
                        RunInput.model_validate({"title":"Run", "clientRunKey":key, "tasks":[task]}))
                    return run.id, created
            except RegistryError as e:
                return e.code, False
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(call, keys))
    try:
        results = race(["same","same"])
        assert results[0][0] == results[1][0] and sorted(row[1] for row in results) == [False, True]
        assert race(["new", "newer"]) == [("graph_node_already_bound",False)]*2
        with workspace_scope(ws["workspaceId"]), factory.begin() as db:
            for table in (WorkspaceGraphRun, OrchRun, OrchDispatch):
                assert db.scalar(select(func.count()).select_from(table)) == 1
    finally:
        engine.dispose()


def test_retry_and_old_generation_keep_original_attempts(orch_client, owner, node, hub, sessions, outbox):
    c = orch_client
    ws = registry(c, owner, node[0])
    a = editable()
    assert updated(c, owner, ws, [a]).status_code == 200
    res = create(c, owner, [task_input(node[0], ws) | {"actionNodeId":a["id"], "graphRevision":1}],
                 clientRunKey="exact-attempt")
    assert res.status_code == 201, res.text
    first_id = read(c, owner, ws).json()["nodes"][0]["attempts"][0]["dispatchId"]
    hub.reply = lambda frame: {**binding_reply(frame), "sessionId":"session-"+frame["dispatchId"]}
    def finish(ident, state):
        assert prepare(sessions, hub) == 1
        fence = {"operationId":ident, "deliveryFence":1, "sessionId":"session-"+ident}
        assert start(c, node[1], ident, **fence) == {"started": True}
        return report(c, node[1], ident, state=state, **fence).json()["changed"]
    assert finish(first_id, "failed")
    first, second = read(c, owner, ws).json()["nodes"][0]["attempts"]
    assert first["dispatchId"] == first_id and first["receiptReceived"] and first["state"] == "failed"
    assert second["dispatchId"] != first_id and not second["receiptReceived"]
    assert finish(second["dispatchId"], "succeeded")
    assert c.post(f"{DEV}/workspaces/{ws['id']}/renew", headers=owner,
                  json={"expectedGeneration":1, "desiredNodeId":node[0], "desiredBaseSha":"c"*40}).status_code == 200
    assert read(c, owner, ws, gen=2).json()["nodes"] == []
    info = read(c, owner, ws, gen=1).json()["nodes"][0]
    assert info["state"] == "succeeded"
    a1,a2 = info["attempts"]
    assert (a1["attempt"],a2["attempt"]) == (1,2) and a1["checkoutId"] != a2["checkoutId"]
    for exact in (a1,a2):
        assert exact["receiptReceived"] and exact["headSha"] is None
        recovered = c.get(f"{DEV}/workspaces/{ws['id']}/sessions/{exact['dispatchId']}",headers=owner)
        assert recovered.status_code == 200, recovered.text
        assert (recovered.json()["dispatchId"], recovered.json()["checkoutId"], recovered.json()["workspaceGeneration"]) == (
            exact["dispatchId"], exact["checkoutId"], 1)
