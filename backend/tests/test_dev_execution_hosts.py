"""Route snapshots are advisory and use a fresh, project-allowed authenticated registration."""
import asyncio
from time import monotonic, sleep

import pytest

from app.fleet.execution_hosts import WORKSPACE_CAPABILITIES, explicit_ready_providers, ready_adapter_capabilities
from app.fleet.hub import ConnectedNode, FleetRelayHub
from app.fleet.schemas import AdapterInfo
from test_chat_ingest import _register_node
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_dev_workspaces import PROJECTS, core, post  # noqa: F401
from test_orch import register


CAPS = sorted(WORKSPACE_CAPABILITIES)
PROBED = {"provider": "opencode", "status": "ready", "capabilities": CAPS}


def project(api, user, allowed=()):
    return post(api, PROJECTS, user, {"name": "Route test", "repoKey": "git:" + "a" * 64,
                                     "allowedNodeIds": list(allowed)})


def url(project_id):
    return f"{PROJECTS}/{project_id}/execution-hosts"


def inventory(api, user, project_id, **filters):
    response = api.get(url(project_id), params={"provider": "opencode", **filters}, headers=user)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def connect(ws, node_auth, adapters):
    ws.send_json({"type": "auth", "token": node_auth["Authorization"].split(" ", 1)[1],
                  "hello": {"adapters": adapters, "allowedRoots": ["/private/never-expose"]}})
    assert ws.receive_json()["type"] == "NodeReady"


def wait_state(api, owner, proj, node_id, state):
    expires = monotonic() + 3
    while True:
        host, = inventory(api, owner, proj, nodeId=node_id)["items"]
        if host["state"] == state:
            return host
        assert monotonic() < expires, (host, state)
        sleep(0.02)


def test_inventory_excludes_other_accounts_disallowed_and_revoked_nodes(core, users):
    owner, other = users
    a, token = _register_node(core, owner)
    b, _ = _register_node(core, owner)
    hidden, _ = _register_node(core, owner)
    foreign, _ = _register_node(core, other)
    proj = project(core, owner, [a["id"], b["id"]])["id"]
    assert core.get(url(proj), params={"provider": "opencode"}).status_code == 401
    assert core.get(url(proj), headers=token, params={"provider": "opencode"}).status_code == 401
    assert core.get(url(proj), headers=other, params={"provider": "opencode"}).status_code == 404
    assert core.get(url(proj), headers=owner, params={"provider": "ssh"}).status_code == 422
    assert inventory(core, owner, proj, nodeId=foreign["id"])["items"] == []
    assert inventory(core, owner, proj, nodeId=hidden["id"])["items"] == []
    first = inventory(core, owner, proj, limit=1)
    second = inventory(core, owner, proj, cursor=first["nextCursor"], limit=1)
    assert first["nextCursor"] and second["nextCursor"] is None
    assert sorted([a["id"], b["id"]]) == [row["nodeId"] for row in first["items"] + second["items"]]
    assert core.post(f"/api/v1/fleet/nodes/{a['id']}/revoke", headers=owner).status_code == 200
    assert inventory(core, owner, proj, nodeId=a["id"])["items"] == []


def exercise_snapshots(api, owner):
    a, token = _register_node(api, owner)
    proj, node_id = project(api, owner)["id"], a["id"]
    assert wait_state(api, owner, proj, node_id, "offline")["missingCapabilities"] == []
    with api.websocket_connect("/ws/fleet/node") as ws:
        connect(ws, token, [PROBED])
        ready = wait_state(api, owner, proj, node_id, "ready")
        assert ready == {"driver": "registered_node", "nodeId": node_id, "name": a["name"], "platform": "linux",
                         "provider": "opencode", "state": "ready", "missingCapabilities": []}
        for adapters, state, missing in (
            ([PROBED | {"capabilities": ["orch.dispatch.v2"]}], "capability_missing", ["orch.worktree.v1"]),
            ([PROBED | {"status": "unavailable"}], "provider_not_ready", []),
            ([], "provider_not_ready", []),
            ([PROBED, PROBED], "provider_not_ready", []),
            ([PROBED], "ready", []),
        ):
            ws.send_json({"type": "NodeHeartbeat", "adapters": adapters})
            assert wait_state(api, owner, proj, node_id, state)["missingCapabilities"] == missing
        # A fresh connection with no adapter report does not inherit the old ready credentials/metadata.
        with api.websocket_connect("/ws/fleet/node") as replacement:
            connect(replacement, token, [])
            wait_state(api, owner, proj, node_id, "provider_not_ready")
            ws.send_json({"type": "NodeHeartbeat", "adapters": [PROBED]})
            # A subsequent frame from the authoritative connection provides an ordered barrier.
            replacement.send_json({"type": "NodeHeartbeat", "adapters": [PROBED | {"capabilities": []}]})
            assert wait_state(api, owner, proj, node_id, "capability_missing")["missingCapabilities"] == CAPS
    wait_state(api, owner, proj, node_id, "offline")


def test_real_fleet_socket_reports_change_and_never_use_cached_adapters(core, users):
    exercise_snapshots(core, users[0])


def test_postgres_fresh_route_without_pool_connection_held(postgres_client, postgres_sessions):
    name = "route_test"
    exercise_snapshots(postgres_client, register(postgres_client, name))


@pytest.mark.parametrize("reported,expected", [
    ([PROBED | {"status": "error"}], "host_provider_not_ready"), ([], "host_provider_not_ready"),
    ([PROBED | {"provider": "codex"}], "host_provider_not_ready"),
    ([{"provider": "opencode", "capabilities": CAPS}], "host_provider_not_ready"),
    ([PROBED, PROBED | {"status": "unavailable"}], "host_provider_not_ready"),
    ([PROBED | {"capabilities": ["orch.dispatch.v2"]}], "host_capability_missing"),
    ([PROBED | {"capabilities": ["orch.worktree.v1"]}], "host_capability_missing"),
])
def test_bound_delivery_on_replacement_rechecks_same_host_and_does_not_send(reported, expected):
    class Socket:
        calls = []

        async def send_json(self, payload):
            self.calls.append(payload)

    async def scenario():
        hub = FleetRelayHub()
        def connection(node_id, reports):
            parsed = [AdapterInfo.model_validate(row) for row in reports]
            return ConnectedNode(node_id, "tenant", 1, "node", "linux", Socket(),
                                 live_adapter_capabilities=ready_adapter_capabilities(parsed),
                                 live_route_providers=explicit_ready_providers(parsed))
        original = connection("chosen", [PROBED])
        peer = connection("also-online", [PROBED])
        await hub.register_node(original)
        await hub.register_node(peer)
        before = await hub.workspace_route_snapshot("tenant", ["chosen", "also-online"], "opencode")
        assert set(state for state, _ in before.values()) == {"ready"}
        replacement = connection("chosen", reported)
        await hub.register_node(replacement)
        reply = await hub.call_node_rpc("tenant", "chosen",
                                        {"type": "orch.dispatch", "devWorkspaceId": "work", "provider": "opencode"},
                                        timeout=0.1, required_capability="orch.dispatch.v2")
        assert reply == {"ok": False, "code": expected}
        assert not Socket.calls
    asyncio.run(scenario())
