"""Workspace claims use tenant registry identity and current checkout generation."""

import pytest

from test_orch import create, orch_client, owner, register, sessions, tree  # noqa: F401
from test_orch_dispatch import BASE_SHA, hub, node, task_for  # noqa: F401
from test_orch_outbox import accepted, command, outbox, prepare, start  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401


DEV = "/api/v1/fleet/dev"
REPO_KEY = "git:" + "1" * 64


def registry(client, owner, node_id):
    project = client.post(DEV + "/projects", headers=owner, json={"name": "Project", "repoKey": REPO_KEY})
    assert project.status_code == 201, project.text
    workspace = client.post(DEV + "/workspaces", headers=owner, json={
        "name": "Dev", "projectId": project.json()["id"], "clientKey": "fixture",
        "desiredNodeId": node_id, "desiredBaseSha": BASE_SHA,
    })
    assert workspace.status_code == 201, workspace.text
    return workspace.json()


def task_input(node_id, workspace):
    task = task_for(node_id, isolation="worktree")
    return {**task, "devWorkspaceId": workspace["id"], "workspaceGeneration": workspace["generation"]}


def binding_reply(frame):
    return {**accepted(frame), **{k: frame[k] for k in (
        "checkoutId", "devWorkspaceId", "workspaceGeneration", "workspaceRepoKey",
    )}}


def test_bound_dispatch_receipt_visible_before_execution(orch_client, owner, node, hub, sessions, outbox):
    workspace = registry(orch_client, owner, node[0])
    created = create(orch_client, owner, [task_input(node[0], workspace)])
    assert created.status_code == 201, created.text
    run = created.json()
    local = command(sessions, run)
    assert local["payload"]["baseSha"] == BASE_SHA
    assert local["payload"]["workspaceRepoKey"] == REPO_KEY
    hub.reply = binding_reply
    assert prepare(sessions, hub) == 1
    task, = tree(orch_client, owner, run)["tasks"]
    receipt, = task["dispatches"]
    assert (task["devWorkspaceId"], task["workspaceGeneration"]) == (workspace["id"], 1)
    assert receipt["checkoutId"] == local["payload"]["checkoutId"]
    listing = orch_client.get(f"{DEV}/workspaces/{workspace['id']}/checkouts", headers=owner)
    assert listing.status_code == 200
    checkout, = listing.json()["items"]
    assert (checkout["id"], checkout["state"], checkout["cwd"]) == (receipt["checkoutId"], "ready", receipt["cwd"])
    assert start(orch_client, node[1], local["id"], operationId=local["id"], deliveryFence=1) == {"started": True}


@pytest.mark.parametrize("change", ["archive", "renew"])
def test_prepared_old_workspace_cannot_start(orch_client, owner, node, hub, sessions, outbox, change):
    workspace = registry(orch_client, owner, node[0])
    run = create(orch_client, owner, [task_input(node[0], workspace)]).json()
    local = command(sessions, run)
    hub.reply = binding_reply
    assert prepare(sessions, hub) == 1
    payload = {"expectedGeneration": 1}
    if change == "renew":
        payload.update(desiredNodeId=node[0], desiredBaseSha="f" * 40)
    updated = orch_client.post(f"{DEV}/workspaces/{workspace['id']}/{change}", headers=owner, json=payload)
    assert updated.status_code == 200, updated.text
    assert start(orch_client, node[1], local["id"], operationId=local["id"], deliveryFence=1) == {"started": False}
    assert prepare(sessions, hub) == 0


def test_claim_rejects_mismatched_repo_evidence_and_cross_tenant_binding(orch_client, owner, node, hub, sessions, outbox):
    workspace = registry(orch_client, owner, node[0])
    stranger = register(orch_client, "other_dev_workspace_owner")
    denied = create(orch_client, stranger, [task_input(node[0], workspace)])
    assert denied.status_code == 404
    assert hub.calls == []
    run = create(orch_client, owner, [task_input(node[0], workspace)]).json()
    local = command(sessions, run)
    hub.reply = lambda frame: {**binding_reply(frame), "workspaceRepoKey": "git:" + "2" * 64}
    assert prepare(sessions, hub) == 1
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert dispatch["deliveryState"] == "rejected"
    assert dispatch["deliveryErrorCode"] == "workspace_receipt_mismatch"
    assert start(orch_client, node[1], local["id"], operationId=local["id"], deliveryFence=1) == {"started": False}


def test_registered_checkout_and_generation_on_postgres(postgres_client, postgres_sessions, hub, outbox):
    owner = register(postgres_client, "registered_postgres_owner")
    created = postgres_client.post("/api/v1/fleet/nodes", headers=owner, json={"name": "registered-pg"})
    assert created.status_code == 201, created.text
    response = created.json()
    node, token = response["node"], response["nodeToken"]
    hub.online.add((node["workspaceId"], node["id"]))
    workspace = registry(postgres_client, owner, node["id"])
    run = create(postgres_client, owner, [task_input(node["id"], workspace)]).json()
    local = command(postgres_sessions, run)
    hub.reply = binding_reply
    assert prepare(postgres_sessions, hub) == 1
    checkout = postgres_client.get(f"{DEV}/workspaces/{workspace['id']}/checkouts", headers=owner).json()["items"][0]
    assert checkout["state"] == "ready"
    assert checkout["id"] == local["payload"]["checkoutId"]
    renewed = postgres_client.post(f"{DEV}/workspaces/{workspace['id']}/renew", headers=owner, json={
        "expectedGeneration": 1, "desiredNodeId": node["id"], "desiredBaseSha": "c" * 40,
    })
    assert renewed.status_code == 200, renewed.text
    assert start(postgres_client, {"Authorization": f"Bearer {token}"}, local["id"],
                 operationId=local["id"], deliveryFence=1) == {"started": False}


@pytest.mark.parametrize("change,reason", [("archive", "workspace_archived"), ("renew", "stale_generation"),
                                           ("revoke", "node_not_found")])
def test_queued_registered_route_rechecks_workspace_and_node_before_sending(
    orch_client, owner, node, hub, sessions, outbox, change, reason,
):
    workspace = registry(orch_client, owner, node[0])
    run = create(orch_client, owner, [task_input(node[0], workspace)]).json()
    if change == "revoke":
        response = orch_client.post(f"/api/v1/fleet/nodes/{node[0]}/revoke", headers=owner)
    else:
        payload = {"expectedGeneration": 1}
        if change == "renew":
            payload.update(desiredNodeId=node[0], desiredBaseSha="f" * 40)
        response = orch_client.post(f"{DEV}/workspaces/{workspace['id']}/{change}", headers=owner, json=payload)
    assert response.status_code == 200, response.text
    assert prepare(sessions, hub) == 1
    assert hub.calls == []
    task, = tree(orch_client, owner, run)["tasks"]
    dispatch, = task["dispatches"]
    assert dispatch["deliveryState"] == "rejected" and dispatch["deliveryErrorCode"] == reason
