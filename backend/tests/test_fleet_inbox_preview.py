from dataclasses import replace
from pathlib import Path

import pytest

from app import runtime_mode
from app.config import load_runtime_config
from app.fleet import routes
from app.fleet.media_policy import EXPLICIT_MEDIA_TYPES, MAX_PREVIEW_BYTES, SANDBOX_CSP, is_sensitive_path


PREVIEW = "/api/v1/fleet/inbox/preview"
CACHE_CONTROL = "private, no-cache, no-transform"


@pytest.fixture
def inbox(client, users, tmp_path):
    owner, stranger = users
    root = tmp_path / "workspace"
    root.mkdir()

    def create_node(roots):
        result = client.post("/api/v1/fleet/nodes", headers=owner, json={"name": "Preview", "platform": "macos"})
        assert result.status_code == 201
        payload = result.json()
        with client.websocket_connect("/ws/fleet/node") as ws:
            ws.send_json({"type": "auth", "token": payload["nodeToken"], "hello": {"allowedRoots": roots}})
            assert ws.receive_json()["type"] == "NodeReady"
        return payload["node"]["id"]

    node = create_node([str(root)])

    def get(path, *, node_id=node, headers=owner, **params):
        return client.get(PREVIEW, headers=headers, params={"node_id": node_id, "path": str(path), **params})

    return root, node, get, create_node


def test_inbox_preview_allows_file_outside_inbox_within_allowed_roots(inbox):
    root, _, get, _ = inbox
    file = root / "report.log"
    file.write_text("result")
    response = get(file)
    assert response.status_code == 200
    assert response.content == b"result"
    assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert response.headers["Cache-Control"] == CACHE_CONTROL


def test_inbox_preview_is_absent_in_core_mode(client, inbox, monkeypatch):
    root, _, get, _ = inbox
    file = root / "report.txt"
    file.write_text("result")
    assert get(file).status_code == 200
    assert get(file, headers={}).status_code == 401

    settings = replace(runtime_mode.runtime_config, mode="core")
    monkeypatch.setattr(runtime_mode, "runtime_config", settings)
    assert get(file).status_code == 404
    assert get(file, headers={}).status_code == 404
    assert client.get(PREVIEW).status_code == 404


def test_core_client_debug_log_requires_opt_in_and_rotates(client, users, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(routes, "CLIENT_DEBUG_LOG_MAX_BYTES", 32)
    url = "/api/v1/fleet/_debug/client-log"
    headers, _ = users
    env = {
        "STUDIOLO_MODE": "core",
        "DATABASE_URL": "postgresql+psycopg://localhost/test",
        "JWT_SECRET": "test-secret-for-studiolo",
    }
    settings = load_runtime_config(env)
    monkeypatch.setattr(runtime_mode, "runtime_config", settings)
    log = tmp_path / ".hermes" / "logs" / "studiolo-client-debug.log"
    rotated = log.with_suffix(".log.1")

    assert settings.client_debug_log is False
    assert client.post(url, headers=headers, json={"message": "disabled"}).status_code == 404
    assert client.post(url, json={"message": "disabled"}).status_code == 404
    assert not log.parent.exists()

    settings = load_runtime_config({**env, "STUDIOLO_CLIENT_DEBUG_LOG": "true"})
    monkeypatch.setattr(runtime_mode, "runtime_config", settings)
    assert client.post(url, json={"message": "unauthenticated"}).status_code == 401
    for message in ("预览", "下载", "完成"):
        assert client.post(url, headers=headers, json={"message": message}).status_code == 204
    assert log.read_text() == '{"message": "完成"}\n'
    assert rotated.read_text() == '{"message": "下载"}\n'
    assert log.stat().st_size <= 32
    assert rotated.stat().st_size <= 32
    assert set(log.parent.iterdir()) == {log, rotated}

    assert client.post(url, headers=headers, json={"message": "x" * 32}).status_code == 413
    assert log.read_text() == '{"message": "完成"}\n'
    assert rotated.read_text() == '{"message": "下载"}\n'


def test_inbox_preview_rejects_when_node_has_empty_allowed_roots(inbox):
    root, _, get, create_node = inbox
    file = root / ".studiolo-inbox" / "preview.png"
    file.parent.mkdir()
    file.touch()
    node = create_node([])
    assert get(file, node_id=node).status_code == 404


def test_inbox_preview_rejects_outside_allowed_roots_and_symlink_escape(inbox):
    root, _, get, _ = inbox
    outside = root.parent / "outside.pdf"
    outside.touch()
    link = root / "link.pdf"
    link.symlink_to(outside)
    assert get(outside).status_code == 404
    assert get(link).status_code == 404
    assert get(root / "missing.pdf").status_code == 404


def test_inbox_preview_no_existence_oracle_for_oversized_outside_root(inbox):
    root, _, get, _ = inbox
    outside = root.parent / "large.mp4"
    with outside.open("wb") as handle:
        handle.truncate(55 * 1024 * 1024)
    assert get(outside).status_code == get(root.parent / "missing.mp4").status_code == 404


@pytest.mark.parametrize("name", [
    ".env", ".env.local", "server.key", "cert.pem", "credentials.json", ".git/config",
    ".ssh/id_rsa", "Secrets/report.log", "tokens.keychain-db", "service-account-prod.json",
])
def test_inbox_preview_blocks_sensitive_credential_files(inbox, name):
    root, _, get, _ = inbox
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch()
    assert is_sensitive_path(Path(name))
    assert get(file).status_code == 404
    alias = root / "alias.txt"
    alias.symlink_to(file)
    assert get(alias).status_code == 404


def test_inbox_preview_allows_env_example_not_secret(inbox):
    root, _, get, _ = inbox
    example = root / ".env.example"
    example.touch()
    assert not is_sensitive_path(example)
    assert get(example).status_code == 415
    normal = root / "token-usage.csv"
    normal.touch()
    assert get(normal).status_code == 200


@pytest.mark.parametrize(("suffix", "mime"), EXPLICIT_MEDIA_TYPES.items())
def test_inbox_preview_sets_security_headers_by_type(inbox, suffix, mime):
    root, _, get, _ = inbox
    file = root / f"demo{suffix.upper()}"
    file.touch()
    response = get(file)
    assert response.status_code == 200
    assert response.headers["Content-Type"].split(";")[0] == mime
    assert response.headers["Cache-Control"] == CACHE_CONTROL
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    if suffix in (".html", ".htm", ".svg"):
        assert response.headers["Content-Security-Policy"] == SANDBOX_CSP
    disposition = "attachment" if suffix in (".zip", ".docx", ".xlsx", ".pptx") else "inline"
    assert response.headers["Content-Disposition"].startswith(f"{disposition};")
    assert get(file, download="1").headers["Content-Disposition"].startswith("attachment;")


def test_inbox_preview_enforces_50mib_limit_and_supports_range(inbox, users):
    root, _, get, _ = inbox
    owner, _ = users
    file = root / "demo.mp4"
    with file.open("wb") as handle:
        handle.write(b"0123456789abcdef")
        handle.truncate(MAX_PREVIEW_BYTES)
    response = get(file, headers={**owner, "Range": "bytes=0-15"})
    assert response.status_code == 206
    assert response.headers["Content-Range"] == f"bytes 0-15/{MAX_PREVIEW_BYTES}"
    assert response.content == b"0123456789abcdef"
    with file.open("r+b") as handle:
        handle.truncate(MAX_PREVIEW_BYTES + 1)
    assert get(file, headers={**owner, "Range": "bytes=0-15"}).status_code == 413


def test_inbox_preview_revalidates_if_file_was_overwritten(inbox, users):
    root, _, get, _ = inbox
    owner, _ = users
    file = root / "report.html"
    file.write_text("<p>first</p>")
    etag = get(file).headers["ETag"]
    headers = {**owner, "If-None-Match": etag}
    assert get(file, headers=headers).status_code == 304
    file.write_text("<p>second update</p>")
    response = get(file, headers=headers)
    assert response.status_code == 200
    assert response.content == b"<p>second update</p>"


def test_inbox_preview_rejects_revoked_node_and_other_user(client, users, inbox):
    root, node, get, _ = inbox
    owner, stranger = users
    file = root / "report.txt"
    file.touch()
    assert get(file, headers=stranger).status_code == 404
    assert client.post(f"/api/v1/fleet/nodes/{node}/revoke", headers=owner).status_code == 200
    assert get(file).status_code == 404


def test_inbox_preview_strict_inbox_flag_restores_legacy_restriction(client, inbox, monkeypatch):
    root, _, get, _ = inbox
    monkeypatch.setattr(client.app.state, "inbox_preview_strict_inbox", True)
    ordinary = root / "report.txt"
    ordinary.touch()
    inside = root / ".studiolo-inbox" / "report.txt"
    inside.parent.mkdir()
    inside.touch()
    assert get(ordinary).status_code == 404
    assert get(inside).status_code == 200
