"""Authoritative D04 control ownership and generation fences."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.dev_workspaces import control_lease as lease
from app.dev_workspaces.models import WorkspaceControlLease
from app.dev_workspaces.service import RegistryError
from app.models import utcnow
from app.tenancy import workspace_scope
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_workspace_sessions import prepare_session
from test_orch import orch_client, owner, register, sessions  # noqa: F401
from test_orch_dispatch import hub, node  # noqa: F401
from test_orch_outbox import outbox  # noqa: F401


@pytest.fixture
def control_enabled(outbox, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, workspace_control_enabled=True))


def target_for(workspace, op):
    return lease.Target(devWorkspaceId=workspace["id"], dispatchId=op["id"], workspaceGeneration=1)


def fenced(target, grant):
    return lease.FencedTarget(**target.model_dump(), fence=grant["fence"])


def test_only_owner_can_renew_release_or_use_fence(orch_client, owner, node, hub, sessions, control_enabled):
    workspace, op, _, _ = prepare_session(orch_client, owner, node[0], hub, sessions)
    tenant = workspace["workspaceId"]
    target = target_for(workspace, op)
    a, b = lease.Actor(tenant, 1, str(uuid4())), lease.Actor(tenant, 1, str(uuid4()))
    node_socket = str(uuid4())
    with workspace_scope(tenant), sessions.begin() as db:
        entry = lease.target_entry(db, tenant, target)
        original = lease.acquire(db, a, target, entry, node_socket, "epoch-a")
        assert original["fence"] == 1
        assert lease.acquire(db, a, target, entry, node_socket, "epoch-a") == original
        with pytest.raises(RegistryError, match="workspace_control_held"):
            lease.acquire(db, b, target, entry, node_socket, "epoch-a")
        bound = fenced(target, original)
        with pytest.raises(RegistryError, match="workspace_control_not_owned"):
            lease.release(db, b, bound)
        with pytest.raises(RegistryError, match="workspace_control_node_replaced"):
            lease.authorize(db, a, bound, str(uuid4()), "epoch-a")
        with pytest.raises(RegistryError, match="workspace_control_epoch_changed"):
            lease.authorize(db, a, bound, node_socket, "epoch-b")
        assert lease.renew(db, a, bound, node_socket, "epoch-a")["fence"] == 1
        lease.release(db, a, bound)
        with pytest.raises(RegistryError, match="workspace_control_expired"):
            lease.authorize(db, a, bound, node_socket)
        assert lease.acquire(db, b, target, entry, node_socket, "epoch-a")["fence"] == 2
        with pytest.raises(RegistryError, match="workspace_control_not_owned"):
            lease.release(db, a, bound)
    with workspace_scope(tenant), sessions.begin() as db:
        entry = lease.target_entry(db, tenant, target)
        new = lease.acquire(db, a, target, entry, str(uuid4()), "epoch-b")
        assert new["fence"] == 3
        lease.disconnect(db, b)
        saved = db.scalar(select(WorkspaceControlLease))
        assert saved.owner_user_id == a.user_id and saved.client_connection_id == a.client_id
        saved.expires_at = utcnow() - timedelta(seconds=1)
        db.flush()
        assert lease.acquire(db, b, target, entry, saved.node_connection_id, saved.node_epoch)["fence"] == 4


def test_postgres_only_one_writer_under_contention(postgres_client, postgres_sessions, hub, control_enabled):
    account = register(postgres_client, "control_concurrent")
    node_info, _ = _register_node(postgres_client, account)
    hub.online.add((node_info["workspaceId"], node_info["id"]))
    workspace, op, _, _ = prepare_session(postgres_client, account, node_info["id"], hub, postgres_sessions)
    tenant, connection_id = workspace["workspaceId"], str(uuid4())
    target = target_for(workspace, op)
    clients = [lease.Actor(tenant, 1, str(uuid4())) for _ in range(2)]
    sync = Barrier(2)

    concurrent = create_engine(postgres_sessions.kw["bind"].url, pool_size=2, max_overflow=0)
    transaction = sessionmaker(concurrent)

    def race(actor):
        try:
            with workspace_scope(tenant), transaction.begin() as db:
                entry = lease.target_entry(db, tenant, target)
                sync.wait(timeout=10)
                return lease.acquire(db, actor, target, entry, connection_id, "e1")
        except RegistryError as exc:
            return exc.code

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(race, clients))
    finally:
        concurrent.dispose()
    assert len([result for result in results if isinstance(result, dict) and result["fence"] == 1]) == 1
    assert results.count("workspace_control_held") == 1
    with postgres_sessions() as db:
        assert db.scalars(select(WorkspaceControlLease)).all() == []  # FORCE RLS
    with workspace_scope(tenant), postgres_sessions() as db:
        assert db.scalar(select(WorkspaceControlLease)).fence == 1


def test_reject_untyped_or_extra_terminal_parameters():
    fields = {"devWorkspaceId": str(uuid4()), "dispatchId": str(uuid4()), "workspaceGeneration": 1, "fence": 1}
    assert lease.TerminalAction.model_validate({**fields, "action": "open"}).action == "open"
    for kwargs in [
        {"action": "input", "terminalId": "term-00000000", "data": ""},
        {"action": "input", "terminalId": "term-00000000", "data": "x" * 4097},
        {"action": "open", "cwd": "/a/different/directory"},
        {"action": "open", "nodeId": str(uuid4())},
        {"action": "resize", "terminalId": "term-00000000", "rows": 300, "cols": 120},
        {"action": "signal", "terminalId": "term-00000000", "signal": "SIGKILL"},
    ]:
        with pytest.raises(ValueError):
            lease.TerminalAction.model_validate({**fields, **kwargs})


def test_registered_output_follows_only_the_live_matching_lease(orch_client, owner, node, hub, sessions, control_enabled):
    workspace, op, _, _ = prepare_session(orch_client, owner, node[0], hub, sessions)
    tenant = workspace["workspaceId"]
    target, socket = target_for(workspace, op), str(uuid4())
    a, b = lease.Actor(tenant, 1, str(uuid4())), lease.Actor(tenant, 1, str(uuid4()))
    with workspace_scope(tenant), sessions.begin() as db:
        entry = lease.target_entry(db, tenant, target)
        packet = lease.TerminalReadFrame(**target.model_dump(), type="TerminalOutput",
                                         terminalId="term-" + "a" * 32, checkoutId=entry.ref.checkoutId,
                                         provider=entry.ref.provider, sessionId=entry.ref.sessionId,
                                         nodeEpoch="origin", data="fixture output")

        def audience(frame=packet, source_node=node[0], connection=socket, source_user=1):
            return lease.terminal_output_recipient(db, tenant, source_node, connection, source_user, frame)

        assert audience() is None
        grant = lease.acquire(db, a, target, entry, socket, "origin")
        assert audience() == a.client_id
        assert audience(source_node=str(uuid4())) is None
        assert audience(connection=str(uuid4())) is None
        assert audience(source_user=2) is None
        for field, value in (("provider", "elsewhere"), ("session_id", "another-session"), ("node_epoch", "new")):
            assert audience(packet.model_copy(update={field: value})) is None
        assert audience(packet.model_copy(update={"checkout_id": uuid4()})) is None
        lease.release(db, a, fenced(target, grant))
        assert audience() is None
        lease.acquire(db, b, target, entry, socket, "origin")
        assert audience() == b.client_id
        row = db.scalar(select(WorkspaceControlLease))
        row.expires_at = utcnow() - timedelta(seconds=1)
        db.flush()
        assert audience() is None


def test_registered_terminal_output_only_accepts_own_protocol_fields():
    shared = {"devWorkspaceId": str(uuid4()), "dispatchId": str(uuid4()), "workspaceGeneration": 1,
              "checkoutId": str(uuid4()), "terminalId": "term-" + "a" * 32, "provider": "fixture",
              "sessionId": "only this session", "nodeEpoch": "fixture"}
    for valid in ({"type": "TerminalClosed", "exitCode": 0}, {"type": "TerminalOutput", "data": "hello"}):
        assert lease.TerminalReadFrame.model_validate({**shared, **valid}).type == valid["type"]
    for patch in ({"type": "TerminalClosed", "data": "not-an-exit"}, {"type": "TerminalOutput", "data": "x" * 4097},
                  {"type": "TerminalOutput"}, {"type": "TerminalOutput", "data": "ok", "_clientConnId": "not-authority"}):
        with pytest.raises(ValueError):
            lease.TerminalReadFrame.model_validate({**shared, **patch})
