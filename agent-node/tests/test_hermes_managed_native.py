import asyncio
from dataclasses import replace
import json
import os
from types import SimpleNamespace

import pytest

from agent_node.adapters import hermes_native, hermes_ws
from agent_node.adapters.registry import build_adapter_registry
from agent_node.config import NodeConfig


def fixture_config(tmp_path):
    tmp_path = tmp_path.resolve()
    root = tmp_path / "work"
    root.mkdir()
    profile = tmp_path / "studiolo-native-hermes"
    profile.mkdir(mode=0o700)
    config = NodeConfig("http://127.0.0.1:9012", "sn_live_test", (root,), providers={
        "hermes": {"wsManagedNative": {"profileHome": str(profile), "workspace": str(root)}},
    })
    return config, profile, root


def test_native_opt_in_is_separate_from_legacy_credentials(tmp_path):
    config, profile, root = fixture_config(tmp_path)
    native = build_adapter_registry(config)["hermes"]
    assert native._managed_native.profile_home == profile
    assert native.cron_capabilities()["supported"] is False
    old = build_adapter_registry(replace(config, providers={"hermes": {"wsControlSocket": str(root / "old.sock")}}))["hermes"]
    assert old._managed_native is None
    assert old._control_socket == root / "old.sock"

    for settings in ({"wsUrl": "ws://127.0.0.1:12345/api/ws"}, {"wsToken": "fixture-token"},
                     {"wsControlSocket": str(root / "old.sock")}, {"transport": "acp"}):
        with pytest.raises(ValueError):
            build_adapter_registry(replace(config, providers={
                "hermes": {**config.providers["hermes"], **settings},
            }))
    with pytest.raises(ValueError, match="outside"):
        build_adapter_registry(replace(config, allowed_roots=(tmp_path.resolve(),)))


def test_native_requires_a_private_directory_marker_and_a_socket(tmp_path):
    if os.name != "posix":
        pytest.skip("Unix socket path proof")
    _, home, _ = fixture_config(tmp_path)
    marker = home / ".studiolo-native.json"
    marker.write_text(json.dumps({"profile": hermes_native.SCOPE}))
    marker.chmod(0o644)
    with pytest.raises(PermissionError, match="control file"):
        hermes_native._socket_path(home)
    marker.chmod(0o600)
    path = home / "gateway.sock"
    path.touch(mode=0o600)
    with pytest.raises(PermissionError, match="control path"):
        hermes_native._socket_path(home)
    path.unlink()
    path.symlink_to(marker)
    with pytest.raises(PermissionError, match="control path"):
        hermes_native._socket_path(home)


@pytest.mark.parametrize("override", [
    {"api_origin": "http://localhost:9119"}, {"api_origin": "http://127.0.0.1:9119/path"},
    {"api_origin": "http://127.0.0.1:9119?token=ignored"}, {"api_origin": "http://127.0.0.1:65536"},
    {"api_origin": "https://127.0.0.1:9119"}, {"api_origin": "http://[::1]:9119"},
    {"studioloProfile": "ordinary-hermes"}, {"hermes_home": "/different-profile"},
    {"authority_epoch": True}, {"served_profiles": []}, {"instance_id": "previous-process"},
])
def test_native_refuses_unexpected_identity_before_requesting_ticket(tmp_path, monkeypatch, override):
    if os.name != "posix":
        pytest.skip("Unix socket control")
    _, home, _ = fixture_config(tmp_path)
    monkeypatch.setattr(hermes_native, "_socket_path", lambda _: (home / "gateway.sock", (1, 1)))

    def identify(endpoint, verb, params=None):
        assert verb == "identify"  # A wrong identity may not mint credentials.
        return {**identity(home), **override}

    monkeypatch.setattr(hermes_native, "_request", identify)
    with pytest.raises(PermissionError):
        hermes_native.credentials(home)


def identity(home):
    return {"api_origin": "http://127.0.0.1:9119", "studioloProfile": hermes_native.SCOPE, "state": "ready",
            "instance_id": "a" * 32, "hermes_home": str(home), "runtime_protocol": 1, "authority_epoch": 2,
            "served_profiles": [{"profile_id": str(home), "home": str(home)}]}


def test_native_ticket_is_bound_to_identified_peer_profile_and_epoch(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Unix socket control")
    _, home, _ = fixture_config(tmp_path)
    endpoint = (home / "gateway.sock", (1, 2))
    monkeypatch.setattr(hermes_native, "_socket_path", lambda _: endpoint)
    runtime_id = identity(home)["instance_id"]
    ticket_reply = {"profile_id": str(home), "instance_id": runtime_id, "runtime_protocol": 1, "ticket": "b" * 43}

    def request(actual, verb, params=None):
        assert actual == endpoint
        if verb == "identify":
            return identity(home)
        assert verb == "session-ticket" and params == {
            "profile_id": str(home), "instance_id": runtime_id, "purpose": "interactive", "scope": "profile",
        }
        return ticket_reply

    monkeypatch.setattr(hermes_native, "_request", request)
    runtime, protocols = hermes_native.credentials(home)
    assert runtime.ws_url == "ws://127.0.0.1:9119/api/ws"
    assert protocols == [hermes_native.WS_PROTOCOL, "hermes-gateway-ticket." + "b" * 43]
    assert not runtime.matches({"profile_id": str(home), "instance_id": runtime_id, "authority_epoch": 3,
                                "capabilities": ["durable-admission-v1"]})
    ticket_reply["profile_id"] = "other"
    with pytest.raises(PermissionError, match="ticket"):
        hermes_native.credentials(home)


def test_native_rejects_wrong_kernel_peer_before_sending_data(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Unix peer identity")
    _, home, _ = fixture_config(tmp_path)
    path = home / "gateway.sock"

    class Peer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, seconds):
            assert 0 < seconds <= 2

        def connect(self, actual):
            assert actual == str(path)

        def sendall(self, data):
            pytest.fail("No request may reach an unauthenticated Unix peer")

    monkeypatch.setattr(hermes_native.socket, "socket", lambda *args: Peer())
    monkeypatch.setattr(hermes_native, "_private", lambda *args: SimpleNamespace(st_dev=1, st_ino=2))
    monkeypatch.setattr(hermes_native, "_peer_uid", lambda _: os.getuid() + 1)
    with pytest.raises(PermissionError, match="peer"):
        hermes_native._request((path, (1, 2)), "session-ticket", {})


def test_native_failed_bootstrap_does_not_fall_back_to_dashboard(tmp_path, monkeypatch):
    config, _, _ = fixture_config(tmp_path)
    adapter = build_adapter_registry(config)["hermes"]

    def unavailable(_):
        raise FileNotFoundError("fixture control socket missing")

    async def dashboard():
        pytest.fail("The dedicated native path must not read the Dashboard")

    async def run():
        monkeypatch.setattr(hermes_native, "credentials", unavailable)
        monkeypatch.setattr(adapter, "_credentials", dashboard)
        with pytest.raises(FileNotFoundError):
            async with adapter._dial():
                pytest.fail("The native adapter accepted a connection without a native control grant")

    asyncio.run(run())


def test_native_redirect_errors_are_fatal():
    redirect = RuntimeError("fixture handshake redirect")
    assert hermes_ws._NativeWebSocket.process_redirect(None, redirect) is redirect
