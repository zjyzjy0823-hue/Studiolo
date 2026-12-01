import base64

import pytest

from agent_node.config import PathOutsideAllowedRootsError
from agent_node.media_policy import is_sensitive_path
from agent_node.workspace_tools import read_workspace_file


@pytest.mark.parametrize("name", [
    ".env",
    ".env.local",
    "secrets/config.json",
    ".ssh/id_rsa",
    "server.pem",
    "app.key",
])
def test_sensitive_path_identifies_credentials(tmp_path, name):
    assert is_sensitive_path(tmp_path / name) is True


@pytest.mark.parametrize("name", [
    ".env.example",
    ".env.sample",
    ".env.template",
    "README.md",
    "src/main.py",
    "config.json",
])
def test_sensitive_path_allows_examples_and_regular_files(tmp_path, name):
    assert is_sensitive_path(tmp_path / name) is False


def test_read_workspace_file_resolves_relative_path_from_cwd(tmp_path):
    cwd = tmp_path / "session"
    cwd.mkdir()
    (tmp_path / "notes.txt").write_text("root notes", encoding="utf-8")
    (cwd / "notes.txt").write_text("session notes", encoding="utf-8")

    result = read_workspace_file(cwd, (tmp_path,), "notes.txt")

    assert result["content"] == "session notes"


def test_read_workspace_file_accepts_absolute_path_inside_allowed_root(tmp_path):
    cwd = tmp_path / "session"
    cwd.mkdir()
    path = tmp_path / "notes.txt"
    path.write_text("root notes", encoding="utf-8")

    result = read_workspace_file(cwd, (tmp_path,), str(path))

    assert result["content"] == "root notes"


def test_read_workspace_file_rejects_absolute_path_outside_allowed_root(tmp_path):
    allowed_root = tmp_path / "workspace"
    allowed_root.mkdir()
    path = tmp_path / "notes.txt"
    path.write_text("outside the workspace", encoding="utf-8")

    with pytest.raises(PathOutsideAllowedRootsError):
        read_workspace_file(allowed_root, (allowed_root,), str(path))


def test_read_workspace_file_rejects_credentials_inside_allowed_root(tmp_path):
    path = tmp_path / ".env"
    path.write_text("EXAMPLE_VALUE=placeholder", encoding="utf-8")

    with pytest.raises(PermissionError, match="敏感凭据文件"):
        read_workspace_file(tmp_path, (tmp_path,), path.name)


def test_read_workspace_file_truncates_text_over_256_kib(tmp_path):
    limit = 256 * 1024
    path = tmp_path / "notes.txt"
    path.write_bytes(b"a" * limit + b"b")

    result = read_workspace_file(tmp_path, (tmp_path,), path.name)

    assert result["truncated"] is True
    assert result["sizeBytes"] == limit + 1
    assert result["content"] == "a" * limit


def test_read_workspace_file_returns_base64_at_eight_mib_limit(tmp_path):
    payload = b"\x00a" * (4 * 1024 * 1024)
    path = tmp_path / "data.bin"
    path.write_bytes(payload)

    result = read_workspace_file(tmp_path, (tmp_path,), path.name)

    assert result["isBinary"] is True
    assert result["truncated"] is False
    assert result["mime"] == "application/octet-stream"
    assert base64.b64decode(result["base64Data"], validate=True) == payload


def test_read_workspace_file_omits_base64_over_eight_mib(tmp_path):
    size = 8 * 1024 * 1024 + 1
    path = tmp_path / "data.bin"
    with path.open("wb") as handle:
        handle.truncate(size)

    result = read_workspace_file(tmp_path, (tmp_path,), path.name)

    assert result["isBinary"] is True
    assert result["truncated"] is True
    assert result["sizeBytes"] == size
    assert "base64Data" not in result


@pytest.mark.parametrize(("filename", "payload", "mime"), [
    ("image.png", b"\x89PNG\r\n\x1a\n", "image/png"),
    ("image.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
])
def test_read_workspace_file_infers_image_mime(tmp_path, filename, payload, mime):
    path = tmp_path / filename
    path.write_bytes(payload)

    result = read_workspace_file(tmp_path, (tmp_path,), path.name)

    assert result["mime"] == mime


@pytest.mark.parametrize(("content", "line_count"), [
    ("first\nsecond\nthird", 3),
    ("", 0),
])
def test_read_workspace_file_counts_text_lines(tmp_path, content, line_count):
    path = tmp_path / "notes.txt"
    path.write_text(content, encoding="utf-8")

    result = read_workspace_file(tmp_path, (tmp_path,), path.name)

    assert result["lineCount"] == line_count
