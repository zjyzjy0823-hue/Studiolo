"""Core contract for an explicitly pinned OpenCode orchestration model."""

import asyncio

import pytest

from app.orch import leases
from test_orch import orch_client, owner, sessions, tree  # noqa: F401
from test_orch_dispatch import (  # noqa: F401
    WORKTREE_CAPABILITY, create_run, hub, node, report, set_dispatch_enabled, task_for, worktree_receipt,
)


GO_MODEL = "opencode-go/deepseek-v4.1-flash"


def opencode_task(node_id, model=GO_MODEL, *, isolation="worktree"):
    task = task_for(node_id, provider="opencode", isolation=isolation)
    task["payload"]["model"] = model
    return task


def test_core_propagates_the_exact_model_and_does_not_redispatch_on_unavailability(
    orch_client, owner, node, hub, sessions, monkeypatch,
):
    set_dispatch_enabled(monkeypatch, True)
    hub.reply = lambda frame: worktree_receipt(frame["dispatchId"])
    run = create_run(orch_client, owner, [opencode_task(node[0])])
    _, _, frame, _ = hub.calls[0]
    assert (frame["provider"], frame["isolation"], frame["model"]) == ("opencode", "worktree", GO_MODEL)
    assert hub.required_capabilities == [WORKTREE_CAPABILITY]
    dispatch_id = frame["dispatchId"]
    claim = orch_client.post(f"/api/v1/orch/dispatches/{dispatch_id}/start", headers=node[1],
                             json={"sessionId": "local-session"})
    assert claim.json() == {"started": True}
    response = report(orch_client, node[1], dispatch_id, state="failed", errorCode="opencode_model_unavailable")
    assert response.json() == {"changed": True}
    asyncio.run(leases.sweep_leases(sessions, hub=hub))
    stored, = tree(orch_client, owner, run)["tasks"]
    assert stored["payload"]["model"] == GO_MODEL
    assert stored["status"] == "failed" and stored["errorCode"] == "opencode_model_unavailable"
    assert len(hub.calls) == len(stored["dispatches"]) == 1


@pytest.mark.parametrize(("model", "mode"), [
    ("deepseek-v4.1-flash", "worktree"),
    ({"provider": "opencode-go"}, "worktree"),
    (GO_MODEL, "shared"),
])
def test_core_does_not_dispatch_an_invalid_explicit_model(orch_client, owner, node, hub, monkeypatch, model, mode):
    set_dispatch_enabled(monkeypatch, True)
    run = create_run(orch_client, owner, [opencode_task(node[0], model, isolation=mode)])
    stored, = tree(orch_client, owner, run)["tasks"]
    dispatch, = stored["dispatches"]
    assert not hub.calls
    assert stored["status"] == "failed"
    assert dispatch["errorCode"] == "invalid_isolated_model"
