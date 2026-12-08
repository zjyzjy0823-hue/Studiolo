"""Exercise claim → question → reply → worker read via the authenticated Core API."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.database import get_db
from app.main import app
from app.models import utcnow
from app.orch.leases import reclaim_expired_leases
from app.orch.models import OrchDispatch, OrchGate
from app.tenancy import workspace_scope
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import create, orch_client, owner, register, sessions, tree  # noqa: F401
from test_orch_dispatch import hub, node, report  # noqa: F401
from test_orch_outbox import accepted, outbox, prepare, start, submit  # noqa: F401


def ready(client, sessions, owner, node_id, auth, hub, run=None):
    run = run or submit(client, owner, node_id)
    hub.reply = accepted
    assert prepare(sessions, hub) == 1
    frame = hub.calls[-1][2]
    operation = frame["operationId"]
    proof = dict(sessionId="local-session", requestKey="design.step:1", deliveryFence=frame["deliveryFence"])
    assert start(client, auth, operation, operationId=operation, deliveryFence=proof["deliveryFence"])["started"]
    return run, operation, proof


def endpoint(operation):
    return f"/api/v1/orch/dispatches/{operation}/questions"


def ask(client, auth, operation, proof, question="Which test fixture should I use?"):
    return client.post(endpoint(operation), headers=auth, json={**proof, "question": question})


def answer(client, owner, gate_id, operation, key, value):
    return client.post(f"/api/v1/fleet/orch/gates/{gate_id}/answer", headers=owner,
                       json={"dispatchId": operation, "requestKey": key, "answer": value})


def read(client, node_auth, operation, proof):
    return client.post(endpoint(operation) + "/read", headers=node_auth, json=proof)


def test_question_is_durable_scoped_and_not_an_approval(orch_client, owner, sessions, hub, node, outbox):
    run, operation, proof = ready(orch_client, sessions, owner, *node, hub)
    _, wrong_node = _register_node(orch_client, owner)
    assert ask(orch_client, wrong_node, operation, proof).status_code == 404
    assert ask(orch_client, node[1], operation, {**proof, "deliveryFence": 999}).status_code == 409
    assert ask(orch_client, node[1], operation, {**proof, "sessionId": "unrelated"}).status_code == 409
    created = ask(orch_client, node[1], operation, proof)
    assert created.status_code == 200, created.text
    gate = created.json()
    assert gate["payload"] == dict(dispatchId=operation, requestKey=proof["requestKey"], attempt=1)
    assert ask(orch_client, node[1], operation, proof).json()["id"] == gate["id"]
    assert ask(orch_client, node[1], operation, proof, "Different question").status_code == 409
    assert tree(orch_client, owner, run)["gates"] == [gate]
    assert read(orch_client, node[1], operation, proof).json()["status"] == "pending"
    assert orch_client.post(f"/api/v1/fleet/orch/gates/{gate['id']}/decide", headers=owner,
                            json={"decision":"approve"}).status_code == 409
    other = register(orch_client, "other_question_owner")
    assert orch_client.get(f"/api/v1/fleet/orch/runs/{run['id']}", headers=other).status_code == 404
    assert answer(orch_client, other, gate["id"], operation, proof["requestKey"], "no").status_code == 404
    assert answer(orch_client, owner, gate["id"], operation, "unrelated", "no").status_code == 404
    for invalid in ("", "   ", "x"*501):
        assert answer(orch_client, owner, gate["id"], operation, proof["requestKey"], invalid).status_code == 422
    result = answer(orch_client, owner, gate["id"], operation, proof["requestKey"], "选择 B")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "answered" and result.json()["decisionBy"]
    assert answer(orch_client, owner, gate["id"], operation, proof["requestKey"], "选择 A").status_code == 409
    assert read(orch_client, node[1], operation, proof).json() == result.json()
    assert len(hub.calls) == 1  # No implicit dispatch, chat turn or approval.


@pytest.mark.parametrize("closure", ["cancel", "expire", "retry"])
def test_closed_attempt_never_returns_answer_to_another_attempt(orch_client, owner, sessions, hub, node, outbox, closure):
    run, old, proof = ready(orch_client, sessions, owner, *node, hub)
    gate = ask(orch_client, node[1], old, proof).json()
    if closure == "cancel":
        assert orch_client.post(f"/api/v1/fleet/orch/runs/{run['id']}/cancel", headers=owner).status_code == 200
    elif closure == "expire":
        with sessions.begin() as db:
            db.execute(update(OrchDispatch).where(OrchDispatch.id == old).values(lease_expires_at=utcnow()-timedelta(seconds=1)))
        assert read(orch_client, node[1], old, proof).status_code == 409  # before the sweep
        assert reclaim_expired_leases(sessions) == 1
    else:
        assert report(orch_client, node[1], old, operationId=old, deliveryFence=proof["deliveryFence"],
                      state="failed", errorCode="provider_unavailable").json() == {"changed": True}
        _, new, new_proof = ready(orch_client, sessions, owner, *node, hub, run=run)
        assert old != new
        assert read(orch_client, node[1], new, new_proof).status_code == 404
        assert answer(orch_client, owner, gate["id"], new, new_proof["requestKey"], "stale").status_code == 404
        fresh = ask(orch_client, node[1], new, new_proof).json()
        assert fresh["id"] != gate["id"] and fresh["payload"]["attempt"] == 2
        assert answer(orch_client, owner, fresh["id"], new, new_proof["requestKey"], "new answer").status_code == 200
    assert read(orch_client, node[1], old, proof).status_code == 409
    assert answer(orch_client, owner, gate["id"], old, proof["requestKey"], "should not run").status_code == 409
    old_row = next(g for g in tree(orch_client, owner, run)["gates"] if g["id"] == gate["id"])
    assert old_row["status"] == "expired" and old_row["decisionNote"] is None


def test_real_pg_concurrent_answers_exactly_one_receiver(postgres_client, postgres_sessions, hub, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(
        runtime_mode.runtime_config, orch_dispatch_enabled=True, orch_outbox_enabled=True))
    owner = register(postgres_client, "question_pg")
    info, auth = _register_node(postgres_client, owner)
    hub.online.add((info["workspaceId"], info["id"]))
    run, operation, proof = ready(postgres_client, postgres_sessions, owner, info["id"], auth, hub)
    gate = ask(postgres_client, auth, operation, proof).json()
    # The shared PG fixture has a single connection. Use two connections to
    # its isolated schema and synchronize at the actual aggregate lock.
    engine = create_engine(postgres_sessions.kw["bind"].url, pool_size=4)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    def db_dep():
        with sessions() as db:
            yield db
    rendezvous = Barrier(2)
    def synchronize(_conn, _cursor, sql, _parameters, _ctx, _many):
        if "FROM orch_runs" in sql and "FOR UPDATE" in sql and "FROM orch_dispatches" in sql:
            rendezvous.wait(timeout=10)
    try:
        event.listen(engine, "before_cursor_execute", synchronize)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setitem(app.dependency_overrides, get_db, db_dep)
            futures = [pool.submit(answer, postgres_client, owner, gate["id"], operation, proof["requestKey"], v)
                       for v in ("ALPHA", "BRAVO")]
            replies = [f.result(timeout=20) for f in futures]
        assert sorted(r.status_code for r in replies) == [200,409]
        winner, = [r.json()["decisionNote"] for r in replies if r.status_code == 200]
        assert read(postgres_client, auth, operation, proof).json()["decisionNote"] == winner
        assert len(tree(postgres_client, owner, run)["gates"]) == 1 and len(hub.calls) == 1
        with workspace_scope("different-workspace"), sessions() as db:
            assert db.scalars(select(OrchGate)).all() == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", ["archive", "renew"])
def test_replaced_workspace_cannot_access_a_previously_answered_question(
        orch_client, owner, sessions, hub, node, outbox, change):
    from test_orch_workspace_binding import DEV, binding_reply, registry, task_input
    workspace = registry(orch_client, owner, node[0])
    run = create(orch_client, owner, [task_input(node[0], workspace)]).json()
    hub.reply = binding_reply
    assert prepare(sessions, hub) == 1
    frame = hub.calls[0][2]
    op = frame["operationId"]
    proof = dict(sessionId="local-session", requestKey="choice", deliveryFence=frame["deliveryFence"])
    assert start(orch_client, node[1], op, operationId=op, deliveryFence=frame["deliveryFence"])["started"]
    gate = ask(orch_client, node[1], op, proof).json()
    assert answer(orch_client, owner, gate["id"], op, "choice", "B").status_code == 200
    payload = {"expectedGeneration":1}
    if change == "renew":
        payload.update(desiredNodeId=node[0], desiredBaseSha="c"*40)
    assert orch_client.post(f"{DEV}/workspaces/{workspace['id']}/{change}", headers=owner, json=payload).status_code == 200
    assert read(orch_client, node[1], op, proof).status_code == 409
    assert ask(orch_client, node[1], op, {**proof, "requestKey":"different"}).status_code == 409
    result = tree(orch_client, owner, run)
    assert result["gates"][0]["decisionNote"] == "B"  # retained tenant-owner audit, not worker delivery


def test_attempt_budget_never_rejects_a_matching_retransmission(orch_client, owner, sessions, hub, node, outbox, monkeypatch):
    monkeypatch.setattr("app.orch.questions.MAX_QUESTIONS_PER_ATTEMPT", 1)
    _, operation, proof = ready(orch_client, sessions, owner, *node, hub)
    gate = ask(orch_client, node[1], operation, proof).json()
    assert ask(orch_client, node[1], operation, {**proof, "requestKey":"second"}).status_code == 429
    assert ask(orch_client, node[1], operation, proof).json()["id"] == gate["id"]
