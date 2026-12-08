"""D13: installation-scoped lookup returns only the exact existing app location."""

from dataclasses import replace
import json
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from app import runtime_mode
from app.config import load_runtime_config
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_workspace_sessions import ingest, prepare_session, snapshot_relay  # noqa: F401
from test_orch import orch_client, owner, register, sessions  # noqa: F401
from test_orch_dispatch import BASE_SHA, hub, node  # noqa: F401
from test_orch_outbox import outbox  # noqa: F401


RESOLVE = "/api/v1/client/workspace-handoff/resolve"
ENROLL = "/api/v1/clients/enroll"


def error(message):
    return {"detail": message, "error": {"code": "request_error", "message": message}}


MISSING = error("workspace_handoff_unavailable")
INVALID = error("invalid_handoff_reference")


def credential(value):
    return {"Authorization": f"Bearer {value}"}


def enroll(client, user):
    result = client.post(ENROLL, headers=user, json={
        "installationId": str(uuid4()), "name": "Fixture Android", "platform": "android", "appVersion": "0.9.19",
    })
    assert result.status_code == 201, result.text
    return result.json()["client"]["id"], credential(result.json()["credential"])


def reference(workspace, operation, **changes):
    return {"version": 1, "workspaceId": workspace["id"], "dispatchId": operation["id"],
            "workspaceGeneration": workspace["generation"], **changes}


def assert_locator(result, workspace, attempt):
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    path = f"/dev-workspaces?workspace={workspace['id']}&session={attempt['id']}"
    assert result.json() == {"path": path}
    parsed = urlsplit(path)
    assert parsed.scheme == parsed.netloc == parsed.fragment == ""
    assert parse_qs(parsed.query) == {"workspace": [workspace["id"]], "session": [attempt["id"]]}


@pytest.fixture
def enable_handoff(monkeypatch):
    with monkeypatch.context() as scoped:
        scoped.setattr(runtime_mode, "runtime_config",
                       replace(runtime_mode.runtime_config, workspace_handoff_enabled=True))
        yield


@pytest.fixture
def handoff_postgres(outbox, enable_handoff, request):
    # Nest PostgreSQL's Core mode override inside the outbox's mode overrides.
    # Reversing the scopes can leave the subsequent Local-only tests in Core.
    client = request.getfixturevalue("postgres_client")
    return client, request.getfixturevalue("postgres_sessions")


@pytest.fixture
def paired(orch_client, owner):
    return enroll(orch_client, owner)


def test_feature_is_configured_and_closed_by_default(orch_client, paired, monkeypatch):
    default = {"JWT_SECRET": "fixture-only-not-a-secret"}
    assert not load_runtime_config(default).workspace_handoff_enabled
    assert load_runtime_config({**default, "STUDIOLO_WORKSPACE_HANDOFF": "true"}).workspace_handoff_enabled
    monkeypatch.setattr(runtime_mode, "runtime_config",
                        replace(runtime_mode.runtime_config, workspace_handoff_enabled=False))
    result = orch_client.post(RESOLVE, headers=paired[1], json={
        "version": 1, "workspaceId": str(uuid4()), "dispatchId": str(uuid4()), "workspaceGeneration": 1,
    })
    assert result.status_code == 404 and result.json() == MISSING


def test_local_mode_never_offers_handoff_even_when_configured(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config",
                        replace(runtime_mode.runtime_config, mode="local", workspace_handoff_enabled=True))
    result = client.post(RESOLVE, json={
        "version": 1, "workspaceId": str(uuid4()), "dispatchId": str(uuid4()), "workspaceGeneration": 1,
    })
    assert result.status_code == 404


def test_resolver_does_not_read_or_navigate_without_separate_user_auth(
    orch_client, owner, node, hub, sessions, outbox, snapshot_relay, enable_handoff, paired,
):
    workspace, attempt, _, session_ref = prepare_session(orch_client, owner, node[0], hub, sessions)
    ingest(orch_client, node[1], attempt["id"])
    payload = reference(workspace, attempt, workspaceId=workspace["id"].upper())

    assert orch_client.post(RESOLVE, json=payload).status_code == 401
    assert orch_client.post(RESOLVE, headers=owner, json=payload).status_code == 401
    for _ in range(2):
        resolved = orch_client.post(RESOLVE, headers=paired[1], json=payload)
        assert_locator(resolved, workspace, attempt)
        assert "local-session" not in resolved.text and "retained body" not in resolved.text

    assert orch_client.get(session_ref, headers=paired[1]).status_code == 401
    assert orch_client.post(session_ref + "/read", headers=paired[1], json={"workspaceGeneration": 1}).status_code == 401
    assert orch_client.get(session_ref, headers=owner).json()["dispatchId"] == attempt["id"]
    assert snapshot_relay.calls == [] and len(hub.calls) == 1


def test_known_foreign_wrong_generation_and_unknown_targets_have_identical_error(
    orch_client, owner, node, hub, sessions, outbox, enable_handoff, paired,
):
    workspace, attempt, route, _ = prepare_session(orch_client, owner, node[0], hub, sessions)
    other_workspace = orch_client.post(route.rsplit("/", 1)[0], headers=owner, json={
        "name": "Other fixture", "projectId": workspace["projectId"], "clientKey": "other-fixture",
        "desiredNodeId": node[0], "desiredBaseSha": BASE_SHA,
    })
    assert other_workspace.status_code == 201, other_workspace.text
    other_user = register(orch_client, "handoff_outside_tenant")
    _, other_client = enroll(orch_client, other_user)
    for headers, payload in (
        (other_client, reference(workspace, attempt)),
        (paired[1], reference(workspace, attempt, workspaceId=str(uuid4()))),
        (paired[1], reference(workspace, attempt, dispatchId=str(uuid4()))),
        (paired[1], reference(workspace, attempt, workspaceGeneration=2)),
        (paired[1], reference(workspace, attempt, workspaceId=other_workspace.json()["id"])),
    ):
        response = orch_client.post(RESOLVE, headers=headers, json=payload)
        assert response.status_code == 404 and response.json() == MISSING


def test_rotated_and_revoked_device_cannot_resolve_again(
    orch_client, owner, node, hub, sessions, outbox, enable_handoff, paired,
):
    workspace, attempt, _, user_ref = prepare_session(orch_client, owner, node[0], hub, sessions)
    client_id, initial = paired
    payload = reference(workspace, attempt)
    assert_locator(orch_client.post(RESOLVE, headers=initial, json=payload), workspace, attempt)

    rotated = orch_client.post(f"/api/v1/clients/{client_id}/credential", headers=owner)
    assert rotated.status_code == 200, rotated.text
    current = credential(rotated.json()["credential"])
    assert orch_client.post(RESOLVE, headers=initial, json=payload).status_code == 401
    assert_locator(orch_client.post(RESOLVE, headers=current, json=payload), workspace, attempt)

    assert orch_client.post(f"/api/v1/clients/{client_id}/revoke", headers=owner).status_code == 200
    assert orch_client.post(RESOLVE, headers=current, json=payload).status_code == 401
    # This contract does not revoke a separate valid user login.
    assert orch_client.get(user_ref, headers=owner).status_code == 200


def test_old_workspace_notification_keeps_original_archive_and_never_dispatches(
    orch_client, owner, node, hub, sessions, outbox, snapshot_relay, enable_handoff, paired,
):
    workspace, attempt, route, session_ref = prepare_session(orch_client, owner, node[0], hub, sessions)
    ingest(orch_client, node[1], attempt["id"])
    renewed = orch_client.post(route + "/renew", headers=owner, json={
        "expectedGeneration": 1, "desiredNodeId": node[0], "desiredBaseSha": BASE_SHA,
    })
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["generation"] == 2
    archived_reference = reference(workspace, attempt)
    assert_locator(orch_client.post(RESOLVE, headers=paired[1], json=archived_reference), workspace, attempt)
    wrong_generation = orch_client.post(RESOLVE, headers=paired[1], json={**archived_reference, "workspaceGeneration": 2})
    assert wrong_generation.status_code == 404 and wrong_generation.json() == MISSING
    authorized = orch_client.post(session_ref + "/read", headers=owner, json={"workspaceGeneration": 1})
    assert authorized.status_code == 200, authorized.text
    assert authorized.json()["reason"] == "old_generation" and authorized.json()["source"] == "core"
    assert snapshot_relay.calls == [] and len(hub.calls) == 1


def test_ambiguous_session_identity_cannot_resolve(
    orch_client, owner, node, hub, sessions, outbox, enable_handoff, paired,
):
    workspace, attempt, _, _ = prepare_session(orch_client, owner, node[0], hub, sessions)
    ingest(orch_client, node[1], str(uuid4()))
    result = orch_client.post(RESOLVE, headers=paired[1], json=reference(workspace, attempt))
    assert result.status_code == 404 and result.json() == MISSING


def test_payload_rejects_secrets_actions_duplicate_keys_invalid_versions_and_oversize(
    orch_client, enable_handoff, paired,
):
    payload = {"version": 1, "workspaceId": str(uuid4()), "dispatchId": str(uuid4()), "workspaceGeneration": 1}
    marker = "fixture-data-must-not-be-reflected"
    for extra in (
        {"message": marker}, {"token": marker}, {"url": "//" + marker}, {"action": "approve"},
        {"sessionId": marker}, {"version": 2}, {"version": True}, {"version": "1"},
        {"workspaceGeneration": True}, {"workspaceGeneration": 0}, {"workspaceGeneration": 2**31},
        {"dispatchId": "../" + marker}, {"workspaceId": str(uuid4()) + "\n"}, {"dispatchId": str(uuid4()).replace("-", "")},
    ):
        result = orch_client.post(RESOLVE, headers=paired[1], json={**payload, **extra})
        assert result.status_code == 422 and result.json() == INVALID and marker not in result.text
    headers = {**paired[1], "content-type": "application/json"}
    raw = json.dumps(payload)
    for body, status in (
        (raw[:-1] + ', "dispatchId": "' + marker + '"}', 422),
        ('{"version": ' + marker, 422),
        ('{"body":"' + marker * 50 + '"}', 413),
    ):
        response = orch_client.post(RESOLVE, headers=headers, content=body)
        assert response.status_code == status and response.json() == INVALID and marker not in response.text
    assert orch_client.post(RESOLVE, headers=paired[1], content=raw).status_code == 415
    assert orch_client.post(RESOLVE + "?action=approve", headers=paired[1], json=payload).status_code == 422


def test_postgres_resolver_sets_tenant_scope_and_rejects_other_enrolled_client(handoff_postgres, hub, snapshot_relay):
    postgres_client, postgres_sessions = handoff_postgres
    user = register(postgres_client, "d13_pg_owner")
    other = register(postgres_client, "d13_pg_other")
    node_info, _ = _register_node(postgres_client, user)
    hub.online.add((node_info["workspaceId"], node_info["id"]))
    workspace, attempt, _, _ = prepare_session(postgres_client, user, node_info["id"], hub, postgres_sessions)
    _, valid = enroll(postgres_client, user)
    _, foreign = enroll(postgres_client, other)
    assert_locator(postgres_client.post(RESOLVE, headers=valid, json=reference(workspace, attempt)), workspace, attempt)
    response = postgres_client.post(RESOLVE, headers=foreign, json=reference(workspace, attempt))
    assert response.status_code == 404 and response.json() == MISSING
    assert snapshot_relay.calls == [] and len(hub.calls) == 1
