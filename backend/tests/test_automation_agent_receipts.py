"""Core reads expose acceptance versus final Agent reporting, with identity and crash fences."""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.api.automation import routes
from app.automation import engine, events
from app.database import get_db
from app.models import AgentTask, AutomationActionReceipt, AutomationExecution, utcnow
from test_agent_runtime import create_agent, credential, runtime, task
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import register


ROOT = "/api/v1/automations"
CLIENT = "/api/v1/client/automations"


@pytest.fixture(params=["sqlite", "postgres"])
def core(request, monkeypatch):
    cli = request.getfixturevalue("client" if request.param == "sqlite" else "postgres_client")
    # Restore this fixture's mode before the PostgreSQL fixture restores its own
    # mode, otherwise a nested patch can leave later Local tests running in Core.
    with monkeypatch.context() as scoped:
        cfg = replace(runtime_mode.runtime_config, mode="core")
        for module in (routes, runtime_mode, events):
            scoped.setattr(module, "runtime_config", cfg)
        gen = cli.app.dependency_overrides[get_db]()
        try:
            factory = sessionmaker(bind=next(gen).get_bind(), expire_on_commit=False)
        finally:
            gen.close()
        yield cli, factory


def enroll(api, owner):
    response = api.post("/api/v1/clients/enroll", headers=owner, json={
        "installationId": str(uuid4()), "name": "Receipt reader fixture", "platform": "android", "appVersion": "1",
    })
    assert response.status_code == 201, response.text
    return {"Authorization": "Bearer " + response.json()["credential"]}


def configure(api, user, agent):
    response = api.post(ROOT, headers=user, json={"name": "Local receipt fixture", "workflow_json": [
        {"kind": "DO", "action": {"type": "agent.run", "config": {"agent_id": agent, "title": "Fixture task"}}}
    ]})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def start(api, user, wid, key=None):
    reply = api.post(f"{ROOT}/{wid}/run", headers=user, json={"request_id": key or str(uuid4())})
    assert reply.status_code == 201, reply.text
    return reply.json()


def claim(factory, worker, expected):
    with factory.begin() as db:
        assert engine.claim(db, worker) == expected


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_receipt_lifecycle_and_crash(core, outcome):
    api, factory = core
    owner, other = register(api, "receipt_owner"), register(api, "receipt_other")
    agent = create_agent(api, owner)
    agent_auth = runtime(credential(api, owner, agent))
    linked = enroll(api, owner)
    foreign = enroll(api, other)
    wid = configure(api, owner, agent)
    stable = str(uuid4())
    queued = start(api, owner, wid, stable)
    assert queued["status"] == "queued" and queued["agentTaskReceipt"]["taskId"] is None
    eid = queued["id"]
    detail_path = f"/{wid}/executions/{eid}"

    def expect(phase, expected_status=None, ident=None):
        result = api.get(ROOT + detail_path, headers=owner).json()
        assert result["agentTaskReceipt"]["phase"] == phase, result
        if ident:
            assert result["agentTaskReceipt"]["taskId"] == ident
        if expected_status:
            assert result["status"] == expected_status
        receipt = result["agentTaskReceipt"]
        assert api.get(CLIENT + detail_path, headers=linked).json()["agentTaskReceipt"] == receipt
        assert api.get(CLIENT + f"/{wid}/executions", headers=linked).json()[0]["agentTaskReceipt"] == receipt
        assert api.get(ROOT + f"/{wid}/executions?runtime=true", headers=owner).json()[0]["agentTaskReceipt"] == receipt
        assert api.get(ROOT + f"/{wid}/runtime", headers=owner).json()["lastAgentTaskReceipt"] == receipt
        assert api.get(ROOT + detail_path, headers=other).status_code == 404
        assert api.get(CLIENT + detail_path, headers=foreign).status_code == 404
        return receipt

    claim(factory, "worker-1", eid)
    def crash():
        raise RuntimeError("fixture response loss")
    with pytest.raises(RuntimeError, match="fixture response loss"):
        engine.run_claimed(factory, eid, "worker-1", after_action=crash)
    task_id = expect("queued", "running")["taskId"]
    assert task_id
    assert start(api, owner, wid, stable)["id"] == eid
    with factory.begin() as db:
        e = db.get(AutomationExecution, eid)
        e.lease_expires_at = utcnow() - timedelta(seconds=1)
    claim(factory, "worker-2", eid)
    engine.run_claimed(factory, eid, "worker-2")
    assert expect("queued", "succeeded", task_id)["claimedAt"] is None
    path = f"/api/agent/tasks/{task_id}"
    assert api.post(path + "/claim", headers=agent_auth).status_code == 200
    ack = expect("claimed", "succeeded", task_id)
    assert ack["claimedAt"] is not None and ack["finishedAt"] is None
    # A similarly named log event is not a terminal runtime transition.
    assert api.post(path + "/events", headers=agent_auth,
                    json={"type": "task.completed", "message": "This log is not authoritative"}).status_code == 201
    assert expect("claimed", "succeeded", task_id)["finishedAt"] is None
    body = ({"result": {"secret_object": "TEST_DO_NOT_PROJECT"}} if outcome == "completed"
            else {"error": "TEST_DO_NOT_PROJECT"})
    reply = api.post(path + ("/complete" if outcome == "completed" else "/fail"), headers=agent_auth, json=body)
    assert reply.status_code == 200, reply.text
    assert expect(outcome, "succeeded", task_id)["finishedAt"] is not None
    assert "TEST_DO_NOT_PROJECT" not in api.get(ROOT + detail_path, headers=owner).text
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(AutomationActionReceipt)) == 1
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 1
    assert api.delete(f"/api/v1/agents/{agent}/tasks/{task_id}", headers=owner).status_code == 204
    assert expect("unverified", "succeeded")["taskId"] is None


def test_unverified_old_history_and_wrong_binding(core):
    api, factory = core
    a, b = register(api, "receipt_scope_a"), register(api, "receipt_scope_b")
    owner_agent = create_agent(api, a, "Origin")
    other_agents = (("same tenant, wrong agent", create_agent(api, a, "Wrong agent"), a),
                    ("foreign agent", create_agent(api, b, "Foreign"), b))
    wid = configure(api, a, owner_agent)
    eid = start(api, a, wid)["id"]
    path = f"{ROOT}/{wid}/executions/{eid}"
    for _, agent, user in other_agents:
        tid = task(api, user, agent)
        with factory.begin() as db:
            row = db.get(AutomationExecution, eid)
            row.status = "succeeded"
            row.result_json = {"taskId": tid}
        # Old JSON is not authority for task identity or outcome.
        assert api.get(path, headers=a).json()["agentTaskReceipt"]["taskId"] is None
        with factory.begin() as db:
            db.add(AutomationActionReceipt(execution_id=eid, result_summary={"taskId": tid}))
        receipt = api.get(path, headers=a).json()["agentTaskReceipt"]
        assert receipt == {"phase": "unverified", "taskId": None, "createdAt": None, "claimedAt": None, "finishedAt": None}
        with factory.begin() as db:
            db.delete(db.get(AutomationActionReceipt, eid))
    sim = api.post(f"{ROOT}/{wid}/test-run", headers=a).json()
    assert "agentTaskReceipt" not in sim and sim["status"] == "success"
