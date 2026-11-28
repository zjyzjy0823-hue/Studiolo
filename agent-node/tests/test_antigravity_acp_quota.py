import asyncio
import json
import subprocess
from unittest.mock import Mock

import pytest

from agent_node.adapters.acp_support import parse_quota_payload
from agent_node.adapters.antigravity import AntigravityAdapter
from agent_node.adapters.registry import build_adapter_registry
from agent_node.config import NodeConfig
from test_antigravity_acp_permissions import command, make_node


SPEC_QUOTA = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8377, "reset_time": "2026-12-03T07:58:43Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9861, "reset_time": "2026-11-28T14:36:37Z"},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.4880, "reset_time": "2026-12-03T02:49:11Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
        ]},
    ]}},
}


def test_parse_spec_quota():
    assert parse_quota_payload(SPEC_QUOTA) == {"status": "ready", "windows": [
        {"group": "Gemini Models", "kind": "secondary", "windowMinutes": 10080, "remainingPercent": 83.8, "resetsAt": 1796284723},
        {"group": "Gemini Models", "kind": "primary", "windowMinutes": 300, "remainingPercent": 98.6, "resetsAt": 1795876597},
        {"group": "Claude and GPT models", "kind": "secondary", "windowMinutes": 10080, "remainingPercent": 48.8, "resetsAt": 1796266151},
        {"group": "Claude and GPT models", "kind": "primary", "windowMinutes": 300, "remainingPercent": 100.0, "resetsAt": None},
    ]}


def test_quota_monthly_clamping_and_window_limit():
    def bucket(fraction, window="monthly", reset="2026-11-28T22:36:37+08:00"):
        return {"window": window, "remaining_fraction": fraction, "reset_time": reset}

    buckets = [bucket(True), bucket(float("inf")), bucket(0.5, window="unknown"),
               bucket(8.0), bucket(-1.0, reset="invalid"), *[bucket(0.5)] * 20]
    parsed = parse_quota_payload({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Models", "buckets": buckets},
    ]}}})
    assert parsed["status"] == "ready"
    assert len(parsed["windows"]) == 16
    assert parsed["windows"][:2] == [
        {"group": "Models", "kind": "monthly", "windowMinutes": None, "remainingPercent": 100.0, "resetsAt": 1795876597},
        {"group": "Models", "kind": "monthly", "windowMinutes": None, "remainingPercent": 0.0, "resetsAt": None},
    ]


@pytest.mark.parametrize("payload", [{"status": "ERROR"}, {"status": "SUCCESS", "command": {"data": []}}])
def test_quota_no_data(payload):
    assert parse_quota_payload(payload) == {"status": "no_data", "windows": []}


@pytest.mark.parametrize("outcome", [
    subprocess.CompletedProcess([], 0, "invalid json\n", ""),
    subprocess.CompletedProcess([], 1, json.dumps(SPEC_QUOTA), ""),
    subprocess.TimeoutExpired("agy", 15),
    FileNotFoundError(),
])
def test_quota_unavailable(tmp_path, monkeypatch, outcome):
    run = Mock(side_effect=outcome) if isinstance(outcome, Exception) else Mock(return_value=outcome)
    monkeypatch.setattr("agent_node.adapters.antigravity.subprocess.run", run)
    adapter = AntigravityAdapter((tmp_path,), command="")
    assert asyncio.run(adapter.read_subscription_quota()) == {"status": "unavailable", "checkedAt": None, "windows": []}
    assert run.call_args.args[0] == ["agy", "-p=/quota", "--output-format", "json"]


def test_quota_command_env_cache_and_manual_refresh(tmp_path, monkeypatch, make_node):
    monkeypatch.delenv("CLOUD_CODE_URL", raising=False)
    stdout = f'log\n{{"status":"ERROR"}}\n{json.dumps(SPEC_QUOTA)}\ntrailing log\n'
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout, ""))
    monkeypatch.setattr("agent_node.adapters.antigravity.subprocess.run", run)
    config = NodeConfig("http://localhost", "local-test", (tmp_path,), providers={
        "antigravity": {"command": "custom-agy", "quotaCommand": "custom-quota", "env": {"QUOTA_TEST": "set"}},
    })
    adapter = build_adapter_registry(config)["antigravity"]
    node = make_node(adapter)

    async def run_test():
        first, cached = await asyncio.gather(adapter.read_subscription_quota(), adapter.read_subscription_quota())
        assert first == cached == {**parse_quota_payload(SPEC_QUOTA), "checkedAt": first["checkedAt"]}
        assert first["checkedAt"] > 0
        run.assert_called_once()
        assert run.call_args.args[0] == ["custom-quota", "-p=/quota", "--output-format", "json"]
        kwargs = run.call_args.kwargs
        assert kwargs["timeout"] == 15
        assert kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
        assert kwargs["env"]["QUOTA_TEST"] == "set"
        assert "CLOUD_CODE_URL" not in kwargs["env"]

        run.return_value = subprocess.CompletedProcess([], 0, '{"status":"ERROR"}', "")
        refresh = await command(node, "subscription.quota.read", None, _rpcId="quota", refresh=True)
        assert refresh["type"] == "SubscriptionQuotaResult"
        assert refresh["status"] == "no_data" and refresh["windows"] == []
        assert (await adapter.read_subscription_quota())["status"] == "no_data"
        assert run.call_count == 2

        cached_at, result = adapter._quota_cache
        adapter._quota_cache = (cached_at - 60, result)
        await adapter.read_subscription_quota()
        assert run.call_count == 3

    asyncio.run(run_test())
