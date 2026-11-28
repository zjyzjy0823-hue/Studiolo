import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest

from agent_node.adapters import codex
from agent_node.adapters.base import AdapterProbe
from agent_node.policy import DeploymentPolicy


def test_policy_defaults(monkeypatch):
    monkeypatch.setenv("STUDIOLO_DEPLOYMENT", "hosted")
    monkeypatch.setenv("STUDIOLO_CODEX_AUTH_MODE", "siwc")
    policy = DeploymentPolicy.from_env({})
    assert policy == DeploymentPolicy(deployment="local", codex_auth_mode="app_server")
    policy.validate()
    assert policy.codex_app_server_allowed()


def test_open_source_policy_allows_app_server():
    policy = DeploymentPolicy(deployment="open_source")
    policy.validate()
    assert policy.codex_app_server_allowed()


@pytest.mark.parametrize("deployment", ["commercial", "hosted"])
@pytest.mark.parametrize("auth_mode", ["app_server", "siwc", "api_key"])
def test_commercial_and_hosted_policies_disallow_app_server(deployment, auth_mode):
    policy = DeploymentPolicy(deployment=deployment, codex_auth_mode=auth_mode)
    policy.validate()
    assert not policy.codex_app_server_allowed()


@pytest.mark.parametrize(
    "env",
    [{"STUDIOLO_DEPLOYMENT": "unknown"}, {"STUDIOLO_CODEX_AUTH_MODE": "unknown"}],
)
def test_invalid_policy_values_raise_on_validation(env):
    policy = DeploymentPolicy.from_env(env)
    with pytest.raises(ValueError, match=next(iter(env))):
        policy.validate()


def test_environment_overrides_and_empty_values(monkeypatch):
    monkeypatch.setenv("STUDIOLO_DEPLOYMENT", "hosted")
    monkeypatch.setenv("STUDIOLO_CODEX_AUTH_MODE", "api_key")
    assert DeploymentPolicy.from_env() == DeploymentPolicy(deployment="hosted", codex_auth_mode="api_key")
    assert DeploymentPolicy.from_env({"STUDIOLO_DEPLOYMENT": "open_source", "STUDIOLO_CODEX_AUTH_MODE": ""}) == (
        DeploymentPolicy(deployment="open_source")
    )
    assert DeploymentPolicy.from_env({"STUDIOLO_DEPLOYMENT": "", "STUDIOLO_CODEX_AUTH_MODE": "siwc"}) == (
        DeploymentPolicy(codex_auth_mode="siwc")
    )


def test_codex_probe_applies_env_policy_and_honors_explicit_override(tmp_path, monkeypatch):
    def binary_probe(provider, command, capabilities):
        assert (provider, command) == ("codex", "custom-codex")
        return AdapterProbe(provider, "codex-cli 0.171.0", "ready", capabilities)

    probe_cli_binary = Mock(side_effect=binary_probe)
    monkeypatch.setattr(codex, "probe_cli_binary", probe_cli_binary)
    monkeypatch.setenv("STUDIOLO_DEPLOYMENT", "commercial")
    monkeypatch.setenv("STUDIOLO_CODEX_AUTH_MODE", "siwc")

    blocked = codex.CodexAdapter((tmp_path,), command="custom-codex")
    allowed = codex.CodexAdapter((tmp_path,), command="custom-codex", policy=DeploymentPolicy())
    blocked_probe = asyncio.run(blocked.probe())
    probe_cli_binary.assert_called_once()

    allowed_probe = asyncio.run(allowed.probe())
    assert allowed_probe.status == "ready"
    assert blocked_probe == replace(allowed_probe, status="unavailable")
