"""Dependency-free checks of config, authority selection and the shipped stdio launch paths."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4


HERE = Path(__file__).resolve().parents[1]
NEW = HERE / "studiolo_mcp.py"
OLD = HERE.parent / "hermes" / "dev_tools_mcp.py"
BRIDGE = runpy.run_path(str(NEW))
READER = BRIDGE["read_private_config"]
Failure = BRIDGE["Failure"]
CORE = "sdt1_" + str(uuid4()) + "." + str(uuid4()) + "." + "S" * 43
LOCAL = "na_live_" + "L" * 43


def endpoint(token, url="http://127.0.0.1:17800"):
    return {"url": url, "token": token}


def private(root, cfg):
    path = root / "settings.json"
    path.touch(mode=0o600)
    path.write_bytes(cfg if isinstance(cfg, bytes) else json.dumps(cfg).encode("utf-8"))
    return path


def wire(script, cfg, frames):
    message = b"".join(f if isinstance(f, bytes) else json.dumps(f, ensure_ascii=False).encode("utf-8") + b"\n"
                       for f in frames)
    p = subprocess.run([sys.executable, "-I", str(script), str(cfg)], input=message,
                       capture_output=True, cwd=cfg.parent, timeout=10)
    return p, [json.loads(line) for line in p.stdout.splitlines()]


def frame(ident, method, params=None):
    obj = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if ident is not None:
        obj["id"] = ident
    return obj


class ConfigTests(unittest.TestCase):
    def test_scoped_and_legacy_configs_normalize_without_network(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = {"core": ("https://core.example", CORE), "local": ("http://[::1]:17800", LOCAL)}
            both = {"core": endpoint(CORE, "https://core.example/"), "local": endpoint(LOCAL, "http://[::1]:17800")}
            self.assertEqual(READER(private(root, both)), expected)
            for group in both:
                self.assertEqual(READER(private(root, {group: both[group]})), {group: expected[group]})
            old = {"coreUrl": both["core"]["url"], "token": CORE}
            self.assertEqual(READER(private(root, old)), {"core": expected["core"]})
            for encoding in ("utf-8-sig", "utf-16"):
                self.assertEqual(READER(private(root, json.dumps(old).encode(encoding))), {"core": expected["core"]})

    def test_configs_fail_closed_never_ignore_misconfigured_group(self):
        bad = [{}, [], {"Core": endpoint(CORE)}, {"local": endpoint(CORE)}, {"core": endpoint(LOCAL)},
               {"core": endpoint(CORE), "local": endpoint("nd_live_" + "Z" * 43)}, {"core": None},
               {"local": {**endpoint(LOCAL), "scopes": ["*"]}},
               {"coreUrl": "https://test.example", "token": CORE, "local": endpoint(LOCAL)},
               b'{"local":{},"local":{}}', b'{"core":1e999}', b'{"core":NaN}']
        bad += [{"local": endpoint(LOCAL, url)} for url in
                ["http://localhost", "http://example.net", "https://owner@core.test", "https://example.test/x",
                 "https://example.test?x=1", "https://example.test#", "https://test:99999", "https://test:0",
                 "https://a\\b", "http://[::1]evil.example", "http:// 127.0.0.1"]]
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            for n, cfg in enumerate(bad):
                with self.subTest(index=n), self.assertRaises((Failure, ValueError)):
                    READER(private(path, cfg))
            with self.assertRaises(Failure):
                READER("settings.json")
            with self.assertRaises(Failure):
                READER(private(path, b"x" * 4097))

    @unittest.skipUnless(os.name == "posix", "POSIX mode enforcement")
    def test_shared_or_symlinked_file_is_not_loaded(self):
        with TemporaryDirectory() as tmp:
            path = private(Path(tmp), {"local": endpoint(LOCAL)})
            path.chmod(0o640)
            with self.assertRaises(Failure):
                READER(path)
            path.chmod(0o600)
            link = Path(tmp) / "linked"
            link.symlink_to(path)
            with self.assertRaises((Failure, OSError)):
                READER(link)


@contextmanager
def service(reply):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.answer()

        def do_POST(self):
            self.answer()

        def answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.command, self.path, self.headers.get("Authorization"), raw))
            status, headers, body = reply(calls[-1])
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class EntryTests(unittest.TestCase):
    def test_both_launch_paths_isolated_utf8_and_protocol_errors(self):
        with TemporaryDirectory() as tmp:
            path = private(Path(tmp), {"coreUrl": "https://uncontacted.invalid", "token": CORE})
            for script, server_name in [(NEW, "studiolo"), (OLD, "studiolo-dev")]:
                with self.subTest(script=script.name):
                    p, results = wire(script, path, [
                        frame(1, "tools/list"), frame("工单", "initialize", {"protocolVersion": "2025-06-18"}),
                        frame(None, "notifications/initialized"), b'{"oops":1e999}\n', frame(2, "ping"),
                        frame(3, "tools/call", {"name": "terminal_run", "arguments": {}}),
                    ])
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(results[0]["error"]["code"], -32600)
                    self.assertEqual(results[1]["id"], "工单")
                    self.assertEqual(results[1]["result"]["serverInfo"]["name"], server_name)
                    self.assertEqual(results[1]["result"]["protocolVersion"], "2025-06-18")
                    self.assertEqual(results[2]["error"]["code"], -32700)
                    self.assertEqual(results[3]["result"], {})
                    self.assertEqual(results[4]["error"]["code"], -32602)
                    self.assertEqual(len(results), 5)
                    self.assertNotIn(CORE.encode(), p.stdout + p.stderr)

    def test_misconfigured_credentials_are_not_printed(self):
        with TemporaryDirectory() as tmp:
            path = private(Path(tmp), {"core": endpoint(LOCAL)})
            p, results = wire(NEW, path, [frame(1, "initialize")])
            self.assertEqual(p.returncode, 1)
            self.assertFalse(results)
            self.assertNotIn(LOCAL.encode(), p.stdout + p.stderr)

    def test_partial_unavailable_no_redirect_no_cross_group_call_on_revoked_scope(self):
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        local_catalog = {"connected": True, "dataScopes": ["ledger:read"], "actions": ["ledger.categories.list"]}
        count = 0
        with service(lambda entry: (200, {}, {})) as (wrong, wrong_calls):
            def core_reply(entry):
                return 307, {"Location": wrong + "/redirected"}, {"detail": CORE}
            def local_reply(entry):
                nonlocal count
                count += 1
                if count >= 2:
                    return 401, {}, {"detail": LOCAL}  # untrusted raw error data must never appear in logs
                return 200, {}, local_catalog | {"tools": [{"name": "ticket_get", "inputSchema": schema}]}
            with service(core_reply) as (core_url, core_calls), service(local_reply) as (local_url, local_calls):
                with TemporaryDirectory() as tmp:
                    path = private(Path(tmp), {"core": endpoint(CORE, core_url), "local": endpoint(LOCAL, local_url)})
                    p, results = wire(NEW, path, [
                        frame(1, "initialize"), frame(2, "tools/list"),
                        frame(3, "tools/call", {"name": "ledger_categories_list"}),
                        frame(4, "tools/call", {"name": "ticket_get"}), frame(5, "tools/list"),
                    ])
                self.assertEqual(p.returncode, 0)
                self.assertEqual([t["name"] for t in results[1]["result"]["tools"]], ["ledger_categories_list"])
                self.assertTrue(results[2]["result"]["isError"])
                self.assertTrue(results[3]["result"]["isError"])
                self.assertEqual(results[4]["error"]["code"], -32603)
                self.assertEqual(len(wrong_calls), 0)
                self.assertEqual([(m, path, token) for m, path, token, _ in core_calls],
                                 [("GET", "/api/v1/agent/dev-tools/catalog", "Bearer " + CORE)] * 3)
                self.assertEqual([(m, path, token) for m, path, token, _ in local_calls],
                                 [("GET", "/api/agent/actions/catalog", "Bearer " + LOCAL)] * 3)
                for secret in (CORE, LOCAL, wrong):
                    self.assertNotIn(secret.encode(), p.stdout + p.stderr)

    def test_core_catalog_cannot_publish_local_or_unbounded_names(self):
        schema = {"type": "object"}
        good = {"name": "ticket_reopen", "inputSchema": schema, "description": "safe"}
        signed_catalog = {"version": 1, "devWorkspaceIds": [], "tools": [
            good, good, {"name": "workspace_graph", "inputSchema": schema},
            {"name": "ledger_transaction_create", "inputSchema": schema}, {"name": "ticket_list", "inputSchema": []},
            {"name": "arbitrary_request", "inputSchema": schema}, {"name": [], "inputSchema": schema},
        ]}
        def reply(entry):
            if entry[0] == "GET":
                return 200, {}, signed_catalog
            return 200, {}, {"revision": 2}
        with service(reply) as (url, calls), TemporaryDirectory() as tmp:
            path = private(Path(tmp), {"core": endpoint(CORE, url)})
            p, results = wire(NEW, path, [
                frame(1, "initialize"), frame(2, "tools/list"),
                frame(3, "tools/call", {"name": "ticket_reopen", "arguments": {"expectedRevision": 1}}),
                frame(4, "tools/call", {"name": "ledger_transaction_create", "arguments": {}}),
            ])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(results[1]["result"]["tools"], [good])
            self.assertEqual(json.loads(results[2]["result"]["content"][0]["text"]), {"revision": 2})
            self.assertTrue(results[3]["result"]["isError"])
            self.assertEqual([x[1] for x in calls], ["/api/v1/agent/dev-tools/catalog"] * 2 +
                             ["/api/v1/agent/dev-tools/call/ticket_reopen"])
            self.assertEqual(json.loads(calls[-1][3]), {"expectedRevision": 1})


if __name__ == "__main__":
    unittest.main()
