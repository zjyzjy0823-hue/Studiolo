"""Real PostgreSQL outbox, RLS, and courier transaction visibility."""

import asyncio
from dataclasses import replace

from sqlalchemy import event, select, text

from app import runtime_mode
from app.orch.models import OrchDispatchCommand
from app.orch.outbox import dispatch_due_commands
from app.tenancy import workspace_scope
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import register, tree
from test_orch_dispatch import hub  # noqa: F401
from test_orch_outbox import accepted, command, start, submit


def test_postgres_durable_outbox_rls_and_two_couriers(postgres_client, postgres_sessions, hub, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(
        runtime_mode.runtime_config, orch_dispatch_enabled=True, orch_outbox_enabled=True,
    ))
    owner = register(postgres_client, "outbox_pg_a")
    other = register(postgres_client, "outbox_pg_b")
    node, auth = _register_node(postgres_client, owner)
    second, _ = _register_node(postgres_client, other)
    hub.online.add((node["workspaceId"], node["id"]))
    run = submit(postgres_client, owner, node["id"])
    operation = command(postgres_sessions, run)["id"]

    with postgres_sessions() as db:
        assert db.scalar(text("SELECT NOT rolsuper AND NOT rolbypassrls FROM pg_roles WHERE rolname=current_user"))
        assert db.scalars(select(OrchDispatchCommand.operation_id)).all() == []
    with workspace_scope(second["workspaceId"]), postgres_sessions() as db:
        assert db.scalars(select(OrchDispatchCommand.operation_id)).all() == []

    pool = postgres_sessions.kw["bind"].pool
    pending = set()

    def checkout(_dbapi, record, _proxy):
        pending.add(id(record))

    def checkin(_dbapi, record):
        pending.discard(id(record))

    async def run_two():
        inbound = asyncio.Event()
        release = asyncio.Event()
        original = hub.call_node_rpc

        async def blocked(workspace, node_id, frame, **kwargs):
            assert not pending, "courier must return its database connection before network I/O"
            assert command(postgres_sessions, run)["state"] == "preparing"
            inbound.set()
            await release.wait()
            return await original(workspace, node_id, frame, **kwargs)

        monkeypatch.setattr(hub, "call_node_rpc", blocked)
        hub.reply = accepted
        first = asyncio.create_task(dispatch_due_commands(postgres_sessions, hub=hub))
        try:
            await asyncio.wait_for(inbound.wait(), timeout=3)
            assert await dispatch_due_commands(postgres_sessions, hub=hub) == 0
        finally:
            release.set()
            assert await first == 1

    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        asyncio.run(run_two())
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)
    assert command(postgres_sessions, run)["state"] == "prepared"
    assert len(hub.calls) == 1
    fence = hub.calls[0][2]["deliveryFence"]
    assert start(postgres_client, auth, operation, operationId=operation, deliveryFence=fence) == {"started": True}
    assert start(postgres_client, auth, operation, operationId=operation, deliveryFence=fence) == {"started": False}
    dispatch, = tree(postgres_client, owner, run)["tasks"][0]["dispatches"]
    assert dispatch["deliveryState"] == "claimed"
