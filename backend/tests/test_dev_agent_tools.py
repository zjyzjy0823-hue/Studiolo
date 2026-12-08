"""Ordinary agent tools share the business services, not human or Fleet credentials."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.dev_agent_tools.contract import TOOLS
from app.dev_agent_tools.models import Call, Grant
from app.dev_agent_tools.routes import call
from app.dev_inbox.models import Ticket
from app.dev_workspaces.models import DevWorkspace
from app.models import utcnow
from app.orch.models import OrchRun
from app.security import HTTPAuthorizationCredentials
from app.tenancy import workspace_scope
from test_chat_ingest import database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_workspaces import bootstrap
from test_orch import register

BASE = "/api/v1/agent/dev-tools"
ALL = sorted({x[0] for x in TOOLS.values()})


@pytest.fixture
def api(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core",
                                                               dev_inbox_enabled=True, dev_agent_tools_enabled=True))
    return client


def register_agent(api, owner, name="Hermes"):
    r = api.post("/api/v1/agents", headers=owner, json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def issue(api, owner, aid, scopes, wids=()):
    r = api.post(BASE + "/grants", headers=owner, json={"agentId": aid, "scopes": scopes, "devWorkspaceIds": list(wids)})
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["token"]}


def run(api, cred, name, args, status=200):
    r = api.post(f"{BASE}/call/{name}", headers=cred, json=args)
    assert r.status_code == status, r.text
    return r.json()


def test_agent_auth_is_distinct_scoped_revocable_and_gate(api, users, database, monkeypatch):
    owner, stranger = users
    aid = register_agent(api, owner)
    grant, token = issue(api, owner, aid, ["ticket:create"])
    assert grant["id"] and grant["token"].startswith("sdt1_")
    cat = api.get(BASE + "/catalog", headers=token).json()
    assert [x["name"] for x in cat["tools"]] == ["ticket_create"]
    assert api.get(BASE + "/catalog", headers=owner).status_code == 401
    runtime_token = api.post(f"/api/v1/agents/{aid}/token", headers=owner).json()["token"]
    assert api.get(BASE + "/catalog", headers={"Authorization": "Bearer " + runtime_token}).status_code == 401
    assert api.get(BASE + "/grants", headers=token).status_code == 401
    inspect = api.get(BASE + "/grants", headers=owner)
    assert grant["token"] not in inspect.text and "secret_hash" not in inspect.text
    assert api.get(BASE + "/grants", headers=stranger).json() == {"items": []}
    assert api.delete(BASE + "/grants/" + grant["id"], headers=stranger).status_code == 404
    assert api.post(BASE + "/grants", headers=stranger, json={"agentId": aid, "scopes": ["ticket:read"]}).status_code == 404
    assert api.post(BASE + "/grants", headers=owner, json={"agentId": aid, "scopes": ["workspace:graph:read"]}).status_code == 422
    args = {"requestKey": str(uuid4()), "title": "do not audit this body"}
    receipt = run(api, token, "ticket_create", args)
    assert set(receipt) == {"ticketId", "revision"}
    run(api, token, "ticket_get", {"ticketId": receipt["ticketId"]}, 403)
    run(api, token, "dispatch_run", {}, 404)
    assert api.get("/api/v1/fleet/dev/inbox/tickets", headers=token).status_code == 401
    assert api.get("/api/agent/actions/catalog", headers=token).status_code == 404
    assert api.get(BASE + "/catalog", headers=token).headers["cache-control"] == "no-store"
    audit = api.get(BASE + "/grants/" + grant["id"] + "/audit", headers=owner)
    assert {row["outcome"] for row in audit.json()["items"]} == {"ok", "rejected_403", "rejected_404"}
    assert args["title"] not in audit.text and grant["token"] not in audit.text
    assert api.patch(f"/api/v1/agents/{aid}", headers=owner, json={"enabled": False}).status_code == 200
    run(api, token, "ticket_create", args, 403)
    assert api.patch(f"/api/v1/agents/{aid}", headers=owner, json={"enabled": True}).status_code == 200
    assert api.delete(BASE + "/grants/" + grant["id"], headers=owner).status_code == 204
    run(api, token, "ticket_create", args, 401)
    other, other_token = issue(api, owner, aid, ["ticket:create"])
    with database() as db:
        db.get(Grant, other["id"]).expires_at = utcnow() - timedelta(seconds=10)
        db.commit()
    run(api, other_token, "ticket_create", args, 401)
    with monkeypatch.context() as p:
        p.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="local"))
        assert api.get(BASE + "/catalog", headers=other_token).status_code == 404
    with monkeypatch.context() as p:
        p.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, dev_agent_tools_enabled=False))
        assert api.post(BASE + "/grants", headers=owner, json={"agentId": aid, "scopes": ["ticket:read"]}).status_code == 404


def test_ticket_author_projection_and_exact_replay(api, users, database):
    owner, stranger = users
    aid = register_agent(api, owner)
    _, token = issue(api, owner, aid, ["ticket:read", "ticket:create", "ticket:note"])
    args = {"title": "一个工单", "rationale": "持久保存", "type": "feature", "labels": ["test"],
            "description": "not an instruction", "requestKey": str(uuid4())}
    r = run(api, token, "ticket_create", args)
    assert run(api, token, "ticket_create", args | {"title": "other"}, 409)["detail"] == "dev_tool_request_changed"
    run(api, token, "ticket_create", args | {"actorId": "admin"}, 422)
    note = {"requestKey": str(uuid4()), "ticketId": r["ticketId"], "expectedRevision": 1, "note": "归属"}
    n = run(api, token, "ticket_note", note)
    assert n["revision"] == 2 and run(api, token, "ticket_note", note) == n
    assert run(api, token, "ticket_create", args) == r  # original, not current, revision
    run(api, token, "ticket_note", note | {"kind": "resolve"}, 422)
    run(api, token, "ticket_note", note | {"requestKey": str(uuid4())}, 409)
    detail = run(api, token, "ticket_get", {"ticketId": r["ticketId"]})
    assert detail["ticket"]["authorKind"] == detail["events"][0]["authorKind"] == "agent"
    assert detail["ticket"]["authorName"] == detail["events"][0]["authorName"] == "Hermes"
    assert "linkedRuns" not in detail["ticket"]
    assert run(api, token, "ticket_list", {"label": "test", "q": "工单"})["counts"]["pending"] == 1
    other_id = register_agent(api, stranger, "Other")
    _, other = issue(api, stranger, other_id, ["ticket:read", "ticket:note"])
    run(api, other, "ticket_get", {"ticketId": r["ticketId"]}, 404)
    run(api, other, "ticket_note", note, 404)
    assert run(api, other, "ticket_list", {})["items"] == []
    with database() as db:
        assert db.scalar(select(func.count()).select_from(Ticket)) == 1
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 0
        records = db.scalars(select(Call).where(Call.request_key.is_not(None))).all()
        assert {c.agent_id for c in records} == {aid}
        assert len(records) == 2 and all("not an instruction" not in str(c.receipt) for c in records)


def test_workspace_proposal_cas_scoped_read_and_no_dispatch(api, users, database):
    owner, stranger = users
    ws = bootstrap(api, owner)[-1]
    other = bootstrap(api, stranger)[-1]
    aid = register_agent(api, owner)
    assert api.post(BASE + "/grants", headers=owner, json={"agentId": aid, "scopes": ["workspace:graph:read"],
                                                           "devWorkspaceIds": [other["id"]]}).status_code == 404
    _, token = issue(api, owner, aid, ALL, [ws["id"]])
    _, read = issue(api, owner, aid, ["workspace:graph:read"], [ws["id"]])
    _, receipt_only = issue(api, owner, aid, ["workspace:receipt:read"], [ws["id"]])
    _, writer = issue(api, owner, aid, ["workspace:draft:write"], [ws["id"]])
    ticket = run(api, token, "ticket_create", {"requestKey": str(uuid4()), "title": "from agent"})
    target = {"workspaceId": ws["id"], "generation": ws["generation"]}
    node_id = str(uuid4())
    node = {"id": node_id, "title": "Review", "prompt": "private", "sourceTicketId": ticket["ticketId"]}
    draft = target | {"requestKey": str(uuid4()), "expectedRevision": 0, "nodes": [node]}
    first = run(api, token, "workspace_propose", draft)
    assert first == target | {"revision": 1}
    assert run(api, token, "workspace_propose", draft) == first
    run(api, token, "workspace_propose", draft | {"expectedRevision": 1}, 409)
    run(api, token, "workspace_propose", draft | {"requestKey": str(uuid4())}, 409)
    run(api, writer, "workspace_propose", draft, 403)  # replay via same principal but not entitled to the link
    run(api, token, "workspace_propose", draft | {"nodes": [node | {"state": "succeeded"}]}, 422)
    run(api, token, "workspace_propose", draft | {"workspaceId": other["id"]}, 404)
    assert run(api, token, "workspace_graph", target)["nodes"][0]["sourceTicketId"] == ticket["ticketId"]
    redacted = run(api, read, "workspace_graph", target)["nodes"][0]
    assert "sourceTicketId" not in redacted and "attempts" not in redacted and "state" not in redacted
    assert run(api, receipt_only, "workspace_receipts", target)["nodes"] == [{"id": node_id, "attempts": []}]
    next_node = {"id": str(uuid4()), "title": "Next", "prompt": "next", "dependsOn": [node_id]}
    addition = draft | {"requestKey": str(uuid4()), "expectedRevision": 1, "nodes": [next_node]}
    # A write-only Agent can add nodes but cannot read, delete, or overwrite a prior human/Agent draft.
    assert run(api, writer, "workspace_propose", addition)["revision"] == 2
    graph = run(api, token, "workspace_graph", target)
    assert [n["id"] for n in graph["nodes"]] == [node_id, next_node["id"]]
    assert graph["nodes"][0]["sourceTicketId"] == ticket["ticketId"]
    run(api, writer, "workspace_propose", addition | {"requestKey": str(uuid4()), "expectedRevision": 2,
                                                     "nodes": [next_node | {"title": "overwrite"}]}, 409)
    run(api, writer, "workspace_propose", addition | {"requestKey": str(uuid4()), "expectedRevision": 2,
                                                     "nodes": []}, 422)
    run(api, receipt_only, "workspace_graph", target, 403)
    run(api, token, "workspace_graph", target | {"workspaceId": other["id"]}, 404)
    with database() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 0
        assert db.scalar(select(func.count()).select_from(DevWorkspace)) == 2


def test_pg_grant_rls_and_same_principal_concurrent_replay(postgres_client, postgres_sessions, monkeypatch):
    api = postgres_client
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config,
                                                               dev_inbox_enabled=True, dev_agent_tools_enabled=True))
    owner = register(api, "dev_agent_pg")
    aid = register_agent(api, owner)
    grant, token = issue(api, owner, aid, ["ticket:create"])
    raw = grant["token"]
    tenant = raw[5:].split(".")[0]
    args = {"requestKey": str(uuid4()), "title": "race"}
    run(api, token, "ticket_get", {"ticketId": str(uuid4())}, 403)  # denied audit after rollback, still tenant scoped
    with postgres_sessions() as db:
        engine = create_engine(db.get_bind().url, pool_size=3)
        assert db.scalars(select(Grant)).all() == []
    with workspace_scope(str(uuid4())), postgres_sessions() as db:
        assert db.scalars(select(Grant)).all() == []
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    go = Barrier(2)

    def write(_):
        with factory() as db:
            go.wait(5)
            return call("ticket_create", args, HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw), db)

    try:
        with ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(write, range(2)))
        assert first == second
        with workspace_scope(tenant), factory() as db:
            assert db.scalar(select(func.count()).select_from(Ticket)) == 1
            assert {r.outcome for r in db.scalars(select(Call))} == {"ok", "replayed", "rejected_403"}
        with factory() as db:
            assert not db.scalars(select(Call)).all()
    finally:
        engine.dispose()
