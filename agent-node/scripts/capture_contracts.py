"""Capture the Codex and OpenCode contracts used by the offline adapter tests."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile
from urllib.request import Request, urlopen


FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
CODEX_VERSION = "0.171.0"
CODEX_SOURCE = Path("/tmp/codex-schema-0171")
OPENCODE_SOURCE = Path("/tmp/opencode-openapi.json")


def _load(directory: Path, name: str) -> dict:
    return json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))


def _variants(schema: dict) -> dict[str, dict]:
    return {variant["properties"]["method"]["enum"][0]: variant["properties"] for variant in schema["oneOf"]}


def _codex_snapshot(directory: Path) -> bytes:
    clients = _variants(_load(directory, "ClientRequest"))
    servers = _variants(_load(directory, "ServerRequest"))
    notifications = _variants(_load(directory, "ServerNotification"))
    schemas = {}
    for method, properties in servers.items():
        name = properties["params"]["$ref"].rsplit("/", 1)[1]
        schemas[method] = {
            "params": _load(directory, name),
            "response": _load(directory, name.removesuffix("Params") + "Response"),
        }
    snapshot = {
        "version": CODEX_VERSION,
        "clientRequests": sorted(clients),
        "serverRequests": sorted(servers),
        "serverNotifications": sorted(notifications),
        "serverRequestSchemas": schemas,
    }
    return (json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def capture_codex() -> bytes:
    try:
        return _codex_snapshot(CODEX_SOURCE)
    except FileNotFoundError:
        with tempfile.TemporaryDirectory(prefix="codex-schema-") as directory:
            version = subprocess.check_output(["codex", "--version"], text=True, timeout=10).strip().split()[-1]
            if version != CODEX_VERSION:
                raise ValueError(f"expected Codex {CODEX_VERSION}, found {version}")
            subprocess.run(["codex", "app-server", "generate-json-schema", "--out", directory], check=True, timeout=60)
            return _codex_snapshot(Path(directory))


def capture_opencode(url: str) -> bytes:
    try:
        source = OPENCODE_SOURCE.read_bytes()
    except FileNotFoundError:
        request = Request(f"{url.rstrip('/')}/doc", headers={"Accept": "application/json"})
        with urlopen(request, timeout=10) as response:
            source = response.read()
    document = json.loads(source)
    if not isinstance(document, dict) or not document.get("openapi") or not document.get("paths"):
        raise ValueError("expected an OpenAPI document with paths")
    return source


def main() -> None:
    codex_default = FIXTURES / "codex" / "protocol.json"
    opencode_default = FIXTURES / "opencode" / "openapi.json"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-out", type=Path, nargs="?", const=codex_default)
    parser.add_argument("--opencode-out", type=Path, nargs="?", const=opencode_default)
    parser.add_argument("--opencode-url", default="http://127.0.0.1:4096")
    args = parser.parse_args()
    if args.codex_out is None and args.opencode_out is None:
        args.codex_out, args.opencode_out = codex_default, opencode_default

    if args.codex_out is not None:
        try:
            snapshot = capture_codex()
            args.codex_out.parent.mkdir(parents=True, exist_ok=True)
            args.codex_out.write_bytes(snapshot)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            parser.exit(1, f"Codex contract capture failed: {exc}\n")
    if args.opencode_out is not None:
        try:
            snapshot = capture_opencode(args.opencode_url)
            args.opencode_out.parent.mkdir(parents=True, exist_ok=True)
            args.opencode_out.write_bytes(snapshot)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"OpenCode contract capture failed: {exc}\n")


if __name__ == "__main__":
    main()
