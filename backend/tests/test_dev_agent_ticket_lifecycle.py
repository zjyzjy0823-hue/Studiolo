"""The scoped ticket MCP uses native Core history, not session credentials or orchestration."""
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from app import runtime_mode
from app.dev_agent_tools.models import Grant
from app.dev_inbox.models import TicketEvent
from app.orch.models import OrchRun
from app.tenancy import workspace_scope
from helpers import BACKEND_ROOT
from test_chat_ingest import database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_action_graph import editable, updated
from test_dev_agent_tools import BASE, api, issue, register_agent, run  # noqa: F401
from test_dev_inbox import BASE as INBOX, spec
from test_orch import create, orch_client, owner, register  # noqa: F401
from test_orch_dispatch import BASE_SHA, hub, node  # noqa: F401
from test_orch_outbox import outbox  # noqa: F401
from test_orch_workspace_binding import DEV, registry, task_input


def change(tid, rev, **fields):
    return {"ticketId": tid, "expectedRevision": rev, "requestKey": str(uuid4()), **fields}


def test_scopes_fenced_lifecycle_replay_and_native_timeline(api, users, database, monkeypatch):
    owner, stranger = users
    aid = register_agent(api, owner, "Ticket agent")
    old_grant, old = issue(api, owner, aid, ["ticket:create", "ticket:read", "ticket:note"])
    status_grant, status = issue(api, owner, aid, ["ticket:status:write"])
    labels_grant, labels = issue(api, owner, aid, ["ticket:labels:write"])
    def catalog(cred):
        return {t["name"] for t in api.get(BASE + "/catalog", headers=cred).json()["tools"]}
    assert catalog(old) == {"ticket_create", "ticket_get", "ticket_list", "ticket_note"}
    transitions = {"ticket_start", "ticket_defer", "ticket_resolve", "ticket_reopen"}
    assert catalog(status) == transitions and catalog(labels) == {"ticket_set_labels"}
    raw = spec(labels=["needs-qa", "ui"])
    native = api.post(INBOX, headers=owner, json=raw).json()
    tid = native["id"]
    foreign = api.post(INBOX, headers=stranger, json=spec()).json()["id"]
    for name in sorted(transitions):
        args = change(tid, 1)
        for denied in (old, labels):
            run(api, denied, name, args, 403)
        run(api, status, name, args | {"ticketId": foreign}, 404)
    set_args = change(tid, 1, labels=["ui", "ready"])
    for denied in (old, status):
        run(api, denied, "ticket_set_labels", set_args, 403)
    run(api, labels, "ticket_set_labels", set_args | {"ticketId": foreign}, 404)
    run(api, status, "ticket_get", {"ticketId": tid}, 403)
    for fields in ({"authorName": "owner_a"}, {"note": "unauthorized"}, {"status":"resolved"}, {"labels":["ok"]}):
        run(api, status, "ticket_start", change(tid, 1, **fields), 422)
    for values in (None, ["x"*33], ["a"]*9, ["x\0y"], "wrong"):
        run(api, labels, "ticket_set_labels", set_args | {"labels": values}, 422)
    # Status transitions are real Inbox events, including direct closing from pending.
    start = change(tid, 1)
    first = run(api, status, "ticket_start", start)
    assert run(api, status, "ticket_reopen", change(tid, 1), 409)["detail"] == "ticket_revision_changed"
    assert run(api, status, "ticket_start", change(tid, 2), 409)["detail"] == "invalid_ticket_transition"
    run(api, status, "ticket_defer", change(tid, 2))
    run(api, status, "ticket_resolve", change(tid, 3))
    run(api, status, "ticket_reopen", change(tid, 4))
    run(api, status, "ticket_start", change(tid, 5))
    run(api, status, "ticket_resolve", change(tid, 6))
    assert run(api, status, "ticket_start", start) == first
    assert run(api, status, "ticket_start", start | {"expectedRevision": 7}, 409)["detail"] == "dev_tool_request_changed"
    assert run(api, old, "ticket_get", {"ticketId": tid})["ticket"]["status"] == "resolved"
    # A whole-set write keeps status/comment count, accepts [] to clear, and stores immutable label history.
    assert run(api, labels, "ticket_set_labels", set_args, 409)["detail"] == "ticket_revision_changed"
    set_args = set_args | {"expectedRevision": 7}
    set_receipt = run(api, labels, "ticket_set_labels", set_args)
    assert set_receipt["revision"] == 8
    assert run(api, labels, "ticket_set_labels", change(tid, 8, labels=["ready", "ui", "ui"]), 409)["detail"] == "ticket_labels_unchanged"
    assert run(api, old, "ticket_list", {"status": None, "label": "ready"})["counts"]["resolved"] == 1
    assert run(api, old, "ticket_list", {"status": None, "label":"needs-qa"})["items"] == []
    assert run(api, labels, "ticket_set_labels", change(tid, 8, labels=[]))["revision"] == 9
    assert run(api, labels, "ticket_set_labels", set_args) == set_receipt
    assert run(api, labels, "ticket_set_labels", set_args | {"labels":[]}, 409)["detail"] == "dev_tool_request_changed"
    detail = run(api, old, "ticket_get", {"ticketId": tid, "limit":2})
    assert (detail["ticket"]["labels"], detail["ticket"]["commentCount"], detail["ticket"]["permalink"]) == ([], 0, f"/dev-inbox?ticket={tid}")
    assert [e["revision"] for e in detail["events"]] == [9, 8] and detail["nextBefore"] == 8
    for e, previous, new in zip(detail["events"], [["ready","ui"], ["needs-qa","ui"]], [[], ["ready","ui"]]):
        assert (e["kind"], e["authorKind"], e["authorName"], e["previousLabels"], e["labels"]) == (
            "set_labels", "agent", "Ticket agent", previous, new)
    earlier = run(api, old, "ticket_get", {"ticketId": tid, "before":8})["events"]
    assert [e["kind"] for e in earlier] == ["resolve","start","reopen","resolve","defer","start"]
    assert all(e["authorKind"] == "agent" and e["authorName"] == "Ticket agent" for e in earlier)
    # The native original create stays idempotent even after edits to a mutable field.
    assert api.post(INBOX, headers=owner, json=raw).status_code == 200
    assert api.post(INBOX, headers=owner, json=raw | {"labels": []}).status_code == 409
    human_edit = {"kind":"set_labels", "labels":["human"], "expectedRevision":9, "requestKey":str(uuid4())}
    path = f"{INBOX}/{tid}/events"
    event = api.post(path, headers=owner, json=human_edit)
    assert event.status_code == 201
    assert (event.json()["authorKind"], event.json()["previousLabels"], event.json()["labels"]) == ("user", [], ["human"])
    assert api.post(path, headers=owner, json=human_edit).json() == event.json()
    assert api.post(path, headers=owner, json=human_edit | {"labels":[]}).status_code == 409
    assert api.post(path, headers=owner, json=human_edit | {"kind":"note","note":"not labels"}).status_code == 422
    assert api.get(path, headers=owner).json()["items"][1] == detail["events"][0]
    with database() as db:
        assert set(db.get(Grant, old_grant["id"]).scopes) == {"ticket:read","ticket:create","ticket:note"}
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 0
        assert db.scalar(select(func.count()).select_from(TicketEvent)) == 9
    audit = api.get(f"{BASE}/grants/{labels_grant['id']}/audit", headers=owner).json()["items"]
    assert {"ok", "replayed", "rejected_403", "rejected_404", "rejected_409", "rejected_422"} <= {e["outcome"] for e in audit}
    assert all(e["agentId"] == aid for e in audit)
    with monkeypatch.context() as p:
        p.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, dev_inbox_enabled=False))
        assert catalog(status) == catalog(labels) == set()
        run(api, status, "ticket_start", start, 403)
        run(api, labels, "ticket_set_labels", set_args, 403)
    assert api.delete(f"{BASE}/grants/{status_grant['id']}", headers=owner).status_code == 204
    run(api, status, "ticket_start", start, 401)


def test_linked_receipts_require_both_exact_workspace_and_ticket_scopes(orch_client, owner, node, outbox, monkeypatch):
    c = orch_client
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config,
                                                               dev_inbox_enabled=True, dev_agent_tools_enabled=True))
    ws = registry(c, owner, node[0])
    result = c.post(f"{DEV}/workspaces", headers=owner, json={
        "projectId":ws["projectId"], "name":"hidden workspace", "clientKey":"different",
        "desiredNodeId":node[0], "desiredBaseSha":BASE_SHA})
    assert result.status_code == 201, result.text
    other = result.json()
    tid = c.post(INBOX, headers=owner, json=spec()).json()["id"]
    aid = register_agent(c, owner)
    read_scope = ["ticket:read", "workspace:receipt:read"]
    _, one = issue(c, owner, aid, read_scope, [ws["id"]])
    _, both = issue(c, owner, aid, read_scope, [ws["id"], other["id"]])
    _, graph = issue(c, owner, aid, ["ticket:read", "workspace:graph:read"], [ws["id"], other["id"]])
    _, just_receipt = issue(c, owner, aid, ["workspace:receipt:read"], [ws["id"]])
    ids = []
    for w in (ws, other):
        n = editable(sourceTicketId=tid)
        assert updated(c, owner, w, [n]).status_code == 200
        r = create(c, owner, [task_input(node[0], w) | {"actionNodeId": n["id"], "graphRevision":1, "baseSha":BASE_SHA}],
                   clientRunKey=n["id"])
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    assert "linkedRuns" not in run(c, graph, "ticket_get", {"ticketId":tid})["ticket"]
    run(c, just_receipt, "ticket_get", {"ticketId":tid}, 403)
    subset = run(c, one, "ticket_get", {"ticketId":tid})["ticket"]["linkedRuns"]
    assert len(subset) == 1 and (subset[0]["workspaceId"], subset[0]["runId"]) == (ws["id"], ids[0])
    assert set(subset[0]) == {"workspaceId","generation","actionNodeId","runId","taskId","state","attempts"}
    assert set(subset[0]["attempts"][0]) == {"dispatchId","checkoutId","attempt","state","startedAt","receiptReceived","headSha"}
    all_links = run(c, both, "ticket_get", {"ticketId":tid})["ticket"]["linkedRuns"]
    assert {x["runId"] for x in all_links} == set(ids)
    assert all("prompt" not in str(x) and "worktreePath" not in str(x) for x in all_links)


def test_pg_upgrade_preserves_legacy_grant_and_history_refuses_destructive_downgrade(postgres_client, postgres_sessions, monkeypatch):
    from alembic import command
    from alembic.config import Config
    c = postgres_client
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config,
                                                               dev_inbox_enabled=True, dev_agent_tools_enabled=True))
    with postgres_sessions() as db:
        assert db.scalar(text("SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname=current_user"))
        url = db.get_bind().url.render_as_string(hide_password=False)
    monkeypatch.setattr("app.database.DATABASE_URL", url)
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    command.downgrade(cfg, "0037_dev_agent_tools")
    owner = register(c, "pre_ticket_labels")
    aid = register_agent(c, owner)
    legacy, token = issue(c, owner, aid, ["ticket:create", "ticket:note", "ticket:read"])
    tenant = legacy["token"][5:].split(".")[0]
    # These inserts use the pre-0038 shape, including the old event check constraint.
    ticket = c.post(INBOX, headers=owner, json=spec(labels=["legacy"])).json()["id"]
    with workspace_scope(tenant), postgres_sessions.begin() as db:
        uid = db.scalar(text("SELECT id FROM users WHERE username='pre_ticket_labels'"))
        db.execute(text("INSERT INTO dev_inbox_events(id,workspace_id,ticket_id,request_key,kind,note,revision,status,"
                        "actor_user_id,actor_key,author_name,created_at) VALUES (:id,:w,:t,:key,'note','old note',2,"
                        "'pending',:u,:actor,'pre_ticket_labels',CURRENT_TIMESTAMP)"),
                   {"id":str(uuid4()),"w":tenant,"t":ticket,"key":str(uuid4()),"u":uid,"actor":f"user:{uid}"})
        db.execute(text("UPDATE dev_inbox_tickets SET revision=2,comment_count=1 WHERE id=:t AND workspace_id=:w"),
                   {"w":tenant,"t":ticket})
    command.upgrade(cfg, "head")
    assert legacy["scopes"] == c.get(BASE+"/grants", headers=owner).json()["items"][0]["scopes"]
    assert {t["name"] for t in c.get(BASE+"/catalog", headers=token).json()["tools"]} == {
        "ticket_create","ticket_note","ticket_list","ticket_get"}
    before = run(c, token, "ticket_get", {"ticketId":ticket})
    assert (before["ticket"]["revision"],before["ticket"]["labels"],before["events"][0]["note"]) == (2,["legacy"],"old note")
    assert before["events"][0]["previousLabels"] is before["events"][0]["labels"] is None
    args = change(ticket, 2, labels=[])
    run(c, token, "ticket_set_labels", args, 403)
    _, label_token = issue(c, owner, aid, ["ticket:labels:write"])
    assert run(c, label_token, "ticket_set_labels", args)["revision"] == 3
    with pytest.raises(RuntimeError, match="preserve the database"):
        command.downgrade(cfg, "0037_dev_agent_tools")
    # The guard checked the tenant via FORCE RLS instead of falsely observing an empty database.
    live = run(c, token, "ticket_get", {"ticketId":ticket})
    assert [(e["kind"],e["labels"]) for e in live["events"]] == [("set_labels",[]),("note",None)]
