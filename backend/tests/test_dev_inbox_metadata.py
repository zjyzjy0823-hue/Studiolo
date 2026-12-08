from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.dev_inbox import service
from app.dev_inbox.models import Ticket, TicketEvent
from app.dev_inbox.schemas import AddEvent, NewTicket
from app.tenancy import workspace_scope
from helpers import BACKEND_ROOT
from test_chat_ingest import _register_node, database  # noqa: F401
from test_dev_inbox import BASE, api, event, post, spec  # noqa: F401


def test_structured_intake_and_server_search_across_pages(api, users):
    a, b = users
    data = spec(type="bug", labels=["os:windows", "ui"], rationale="点击没有反应", title="Windows 100% 工单")
    item = post(api, data, a)
    assert (item["authorKind"], item["authorName"], item["rationale"], item["number"], item["linkedRuns"]) == (
        "user", "owner_a", data["rationale"], 1, [])
    assert set(item["labels"]) == {"os:windows", "ui"} and item["type"] == "bug"
    assert post(api, data | {"labels": ["ui", "os:windows", "ui"]}, a, 200)["id"] == item["id"]
    for change in ({"type": "feature"}, {"labels": []}, {"rationale": "changed"}):
        post(api, data | change, a, 409)
    for bad in ({"labels": ["x" * 33]}, {"labels": ["a"] * 9}, {"rationale": "x"*2001},
                {"type": "typo"}, {"authorName": "Hermes"}):
        post(api, data | bad, a, 422)
    for i in range(3):
        post(api, spec(type="feature", title=f"Feature {i}"), a)
    foreign = post(api, data, b)
    assert foreign["number"] == 1
    assert api.get(BASE, params={"limit": 1}, headers=a).json()["counts"] == {"pending": 4, "active": 0, "resolved": 0}
    for params in ({"q": "windows"}, {"q": "%"}, {"q": "#1"}, {"label": "os:windows", "type":"bug"}, {"q":"ui"}):
        page = api.get(BASE, params=params, headers=a).json()
        assert [r["id"] for r in page["items"]] == [item["id"]]
        assert page["counts"] == {"pending":1, "active":0, "resolved":0}
    assert api.get(BASE, params={"q": "_"}, headers=a).json()["items"] == []
    path = BASE + "/" + item["id"] + "/events"
    post(api, event("start"), a, path=path)
    assert api.get(BASE + "?status=active", headers=a).json()["counts"]["active"] == 1
    post(api, event("start", 2), a, 409, path)
    note = post(api, event("note", 2), a, path=path)
    assert note["authorName"] == "owner_a"
    assert api.get(BASE + "?status=active", headers=a).json()["items"][0]["commentCount"] == 1
    post(api, event("defer", 3), a, path=path)
    assert api.get(BASE + "?status=active", headers=a).json()["items"] == []


def test_agent_identity_survives_shared_request_keys_without_owner_impersonation(api, users, database):
    import pytest
    from app.dev_workspaces.service import RegistryError
    owner, _ = users
    tenant = _register_node(api, owner)[0]["workspaceId"]
    raw = spec(type="improvement", labels=["ui"])
    human = post(api, raw, owner)
    with workspace_scope(tenant), database() as db:
        scopes = {"ticket:create", "ticket:note"}
        a = service.Actor.agent("agent-a", "Hermes A", scopes=scopes)
        b = service.Actor.agent("agent-b", "Hermes B", scopes=scopes)
        t, created = service.create(db, tenant, NewTicket.model_validate(raw), actor=a)
        assert created and t.id != human["id"]
        other, created = service.create(db, tenant, NewTicket.model_validate(raw), actor=b)
        assert created and other.id not in (t.id, human["id"])
        assert (t.author_kind, t.author_name, t.source) == ("agent", a.name, "agent")
        same, created = service.create(db, tenant, NewTicket.model_validate(raw), actor=a)
        assert not created and same.id == t.id
        e = event(rev=1)
        note, _ = service.append(db, tenant, t.id, a, AddEvent.model_validate(e))
        assert note.actor_user_id is None and note.author_name == a.name and note.actor_key == "agent:agent-a"
        second, _ = service.append(db, tenant, t.id, b, AddEvent.model_validate(e | {"expectedRevision":2}))
        assert note.id != second.id
        assert service.append(db, tenant, t.id, a, AddEvent.model_validate(e))[0].id == note.id
        with pytest.raises(RegistryError, match="scope_denied"):
            service.append(db, tenant, t.id, a, AddEvent.model_validate(event("resolve", 3)))
        agent_ticket = t.id
        db.commit()
    remote = api.get(BASE + "/" + agent_ticket, headers=owner).json()
    assert (remote["authorKind"], remote["authorName"], remote["commentCount"]) == ("agent", "Hermes A", 2)


def test_populated_sqlite_upgrade_keeps_uuid_notes_descriptions_and_actor(monkeypatch, tmp_path):
    from alembic import command
    from alembic.config import Config
    from app import database as database_module
    from uuid import uuid4
    url = f"sqlite:///{tmp_path / 'inbox-upgrade.sqlite'}"
    monkeypatch.setattr(database_module, "DATABASE_URL", url)
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    engine = create_engine(url)
    command.upgrade(config, "0034_dev_inbox")
    uid, wid, tid, request_key, eid = 14, str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    body = "### 为什么要开这个工单\n旧动机\n\n### 详细说明\n原始描述"
    values = {"uid":uid, "wid":wid, "tid":tid, "key":request_key, "event":eid, "body":body}
    with engine.begin() as c:
        c.execute(text("INSERT INTO users(id,username,email,password_hash,created_at,updated_at) VALUES "
                       "(:uid,'legacy','legacy@invalid.test','unused',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), values)
        c.execute(text("INSERT INTO workspaces(id,owner_user_id,name,kind,created_at,updated_at) VALUES "
                       "(:wid,:uid,'private','personal',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), values)
        c.execute(text("INSERT INTO dev_inbox_tickets(id,workspace_id,source,source_key,title,description,created_at,status,revision) VALUES "
                       "(:tid,:wid,'studiolo',:key,'Old ticket',:body,CURRENT_TIMESTAMP,'pending',2)"), values)
        c.execute(text("INSERT INTO dev_inbox_events(id,workspace_id,ticket_id,request_key,kind,note,revision,status,actor_user_id,created_at) VALUES "
                       "(:event,:wid,:tid,:key,'note','existing note',2,'pending',:uid,CURRENT_TIMESTAMP)"), values)
    command.upgrade(config, "head")
    with Session(engine) as db, workspace_scope(wid):
        t = db.get(Ticket, tid)
        assert (t.description, t.rationale, t.actor_key, t.author_name, t.type, t.comment_count, t.number) == (
            body, None, "user:14", "legacy", "other", 1, 1)
        assert db.get(TicketEvent, eid).author_name == "legacy"
        same, created = service.create(db, wid, NewTicket(requestKey=request_key,title="Old ticket",description=body))
        assert same.id == tid and not created
        next_ticket, _ = service.create(db, wid, NewTicket(requestKey=uuid4(),title="new"))
        assert next_ticket.number == 2
    command.downgrade(config, "0034_dev_inbox")
    with engine.connect() as c:
        assert c.scalar(text("SELECT note FROM dev_inbox_events WHERE id=:event"), values) == "existing note"
        assert c.scalar(text("SELECT description FROM dev_inbox_tickets WHERE id=:tid"), values) == body
    engine.dispose()
