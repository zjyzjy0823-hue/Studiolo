import json
from pathlib import Path


FIXTURES = Path(__file__).parent / "fixtures"


def test_codex_contract_snapshot():
    protocol = json.loads((FIXTURES / "codex" / "protocol.json").read_bytes())
    assert protocol["version"] == "0.171.0"
    assert len(set(protocol["clientRequests"])) == 110
    assert len(set(protocol["serverRequests"])) == 10
    assert len(set(protocol["serverNotifications"])) == 87
    assert {"error", "serverRequest/resolved", "turn/started", "thread/status/changed"} <= set(protocol["serverNotifications"])
    schemas = protocol["serverRequestSchemas"]
    assert schemas.keys() == set(protocol["serverRequests"])
    for contract in schemas.values():
        assert contract["params"]["type"] == "object"
        assert contract["response"]["type"] == "object"
        assert contract["response"]["properties"]


def test_opencode_contract_snapshot():
    document = json.loads((FIXTURES / "opencode" / "openapi.json").read_bytes())
    paths = document["paths"]
    assert len(paths) == 162
    assert "/api/info" not in paths
    assert {"/session", "/event", "/api/health", "/permission/{requestID}/reply", "/question/{requestID}/reject"} <= paths.keys()
    permission = paths["/permission/{requestID}/reply"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert permission["required"] == ["reply"]
    question = paths["/question/{requestID}/reply"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert question["required"] == ["answers"]
    assert question["properties"]["answers"]["type"] == "array"
