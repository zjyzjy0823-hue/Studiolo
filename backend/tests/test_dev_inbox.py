"""The native inbox is passive; SQL races require an actual non-bypass PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.dev_inbox import service
from app.dev_inbox.models import Ticket, TicketCounter, TicketEvent, TicketLabel
from app.dev_inbox.schemas import AddEvent, NewTicket
from app.dev_workspaces.service import RegistryError
from app.models import User
from app.orch.models import OrchRun
from app.tenancy import workspace_scope
from test_chat_ingest import _register_node, database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import register

BASE = "/api/v1/fleet/dev/inbox/tickets"


def spec(**extra):
    return {"requestKey": str(uuid4()), "title": "检查构建", "description": "这是工单，不是运行许可。", **extra}


def event(kind="note", rev=1, **extra):
    data = {"requestKey": str(uuid4()), "kind": kind, "expectedRevision": rev}
    if kind == "note":
        data["note"] = "追踪进度"
    return data | extra


@pytest.fixture
def api(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core", dev_inbox_enabled=True))
    return client


def post(api, data, auth, code=201, path=BASE):
    res = api.post(path, headers=auth, json=data)
    assert res.status_code == code, res.text
    return res.json()


def test_feature_auth_scope_and_untrusted_input(api, users, monkeypatch):
    a, b = users
    _, node_headers = _register_node(api, a)
    for headers in ({}, node_headers):
        assert api.get(BASE, headers=headers).status_code == 401
    for bad in (dict(source="github"), dict(workspaceId=str(uuid4())), dict(title="  "), dict(requestKey="not-a-uuid"),
                dict(description="x" * 4001), dict(title="x\0y")):
        post(api, spec(**bad), a, 422)
    item = post(api, spec(), a)
    for path in (f"/{item['id']}", f"/{item['id']}/events", f"?cursor={item['id']}"):
        assert api.get(BASE + path, headers=b).status_code == 404
    post(api, event(), b, 404, BASE + f"/{item['id']}/events")
    assert api.get(BASE, headers=b).json()["items"] == []
    for mode, enabled in (("core", False), ("local", True)):
        monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode=mode, dev_inbox_enabled=enabled))
        assert api.get(BASE, headers=a).status_code == 404
        post(api, spec(), a, 404)


def test_durable_receipts_replay_no_duplicate_dispatch(api, users, database):
    a, b = users
    data = spec()
    ticket = post(api, data, a)
    assert post(api, data, a, 200) == ticket and ticket["source"] == "studiolo"
    assert post(api, data | {"title": "another"}, a, 409)["detail"] == "ticket_request_conflict"
    assert post(api, data, b)["id"] != ticket["id"]  # same origin key is harmless in another tenant
    path = BASE + "/" + ticket["id"]
    note = event()
    r = post(api, note, a, path=path + "/events")
    resolved = post(api, event("resolve", 2), a, path=path + "/events")
    assert resolved["status"] == "resolved" and resolved["revision"] == 3
    assert post(api, note, a, 200, path + "/events") == r  # frozen original receipt despite later release
    assert post(api, note | {"note": "new text"}, a, 409, path + "/events")["detail"] == "ticket_event_request_conflict"
    assert post(api, event("resolve", 2), a, 409, path + "/events")["detail"] == "ticket_revision_changed"
    assert post(api, event("resolve", 3), a, 409, path + "/events")["detail"] == "invalid_ticket_transition"
    assert api.get(BASE, headers=a).json()["items"] == []
    assert api.get(BASE + "?status=resolved", headers=a).json()["items"][0]["id"] == ticket["id"]
    reopened = post(api, event("reopen", 3), a, path=path + "/events")
    assert reopened["status"] == "pending" and reopened["revision"] == 4
    page = api.get(path + "/events?limit=2", headers=a).json()
    assert [row["revision"] for row in page["items"]] == [4, 3] and page["nextBefore"] == 3
    assert api.get(path + "/events?before=3", headers=a).json()["items"] == [r]
    assert api.get(path, headers=a).headers["cache-control"] == "no-store"
    assert api.get(path, headers=a).json()["revision"] == 4
    with database() as db:
        assert db.scalar(select(func.count()).select_from(OrchRun)) == 0
        assert db.scalar(select(func.count()).select_from(TicketEvent)) == 3


def test_keyset_list_and_summary_only(api, users):
    owner, _ = users
    old, new = post(api, spec(title="old"), owner), post(api, spec(title="new"), owner)
    first = api.get(BASE + "?limit=1", headers=owner).json()
    assert [v["id"] for v in first["items"]] == [new["id"]] and "description" not in first["items"][0]
    assert first["nextCursor"] == new["id"]
    post(api, event("resolve"), owner, path=BASE + "/" + new["id"] + "/events")
    page = api.get(BASE + "?limit=1&cursor=" + first["nextCursor"], headers=owner).json()
    assert [v["id"] for v in page["items"]] == [old["id"]] and page["nextCursor"] is None


def test_pg_intake_races_and_pooled_rls(postgres_client, postgres_sessions, monkeypatch):
    # The generic fixture deliberately has a single pooled connection. Use independent ones for actual races.
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core", dev_inbox_enabled=True))
    p = postgres_client
    a, b = register(p, "inbox_pg_owner"), register(p, "inbox_pg_other")
    tenant = _register_node(p, a)[0]["workspaceId"]
    foreign = _register_node(p, b)[0]["workspaceId"]
    with postgres_sessions() as db:
        assert db.execute(text("select not (rolsuper or rolbypassrls) from pg_roles where rolname = current_user")).scalar_one()
        engine = create_engine(db.get_bind().url, pool_size=3)
        actor = db.scalar(select(User.id).where(User.username == "inbox_pg_owner"))
    factory = sessionmaker(engine, expire_on_commit=False)
    native = NewTicket.model_validate(spec(labels=["private-tag"]))
    try:
        def raced(fn):
            go = Barrier(2)
            def run(i):
                with workspace_scope(tenant), factory.begin() as db:
                    go.wait(8)
                    try:
                        row, created = fn(db, i)
                        return row.id, created
                    except RegistryError as exc:
                        return exc.code, False
            with ThreadPoolExecutor(2) as pool:
                return list(pool.map(run, [0, 1]))
        rs = raced(lambda db, _: service.create(db, tenant, native))
        ident = rs[0][0]
        assert rs[1][0] == ident and sorted(x[1] for x in rs) == [False, True]
        data = AddEvent.model_validate(event("resolve"))
        rs = raced(lambda db, _: service.append(db, tenant, ident, actor, data))
        assert rs[0][0] == rs[1][0] and sorted(x[1] for x in rs) == [False, True]
        # A distinct current rev on two clients: exactly one can record the reopening.
        rs = raced(lambda db, _: service.append(db, tenant, ident, actor, AddEvent.model_validate(event("reopen", 2))))
        assert sum(x[1] for x in rs) == 1 and ("ticket_revision_changed", False) in rs
        for scope, count in ((tenant, 1), (foreign, 0)):
            with workspace_scope(scope), postgres_sessions() as db:
                assert db.scalar(select(func.count()).select_from(Ticket)) == count
                assert db.scalar(select(func.count()).select_from(TicketEvent)) == 2 * count
                assert db.scalar(select(func.count()).select_from(TicketLabel)) == count
                assert db.scalar(select(func.count()).select_from(TicketCounter)) == count
        with postgres_sessions() as db:
            assert db.scalar(select(func.count()).select_from(Ticket)) == 0
        with workspace_scope(tenant), postgres_sessions() as db:
            with pytest.raises(DBAPIError) as err:
                db.execute(update(TicketEvent).values(workspace_id=foreign))
            assert err.value.orig.sqlstate == "42501"
    finally:
        engine.dispose()
