#!/usr/bin/env python3
"""Opt-in Linux-only, text-only OpenCode 2.4.4 maintenance broker.

Admin-owned private launch/profile; one inherited public TCP endpoint; upstream
has no host listener or external route. Do not run as an ordinary mixed-use server.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import fcntl
from hashlib import sha256
from hmac import compare_digest
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
from threading import RLock, Thread
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

VERSION = "2.4.4"
SCOPE = "linux-dedicated-opencode-2.4.4-text-only"
SID = r"ses_[a-zA-Z0-9_-]{1,100}"
INBOX = r"msg_[a-zA-Z0-9_-]{1,100}"
HEX = r"[a-f0-9]{32}"
LIMIT = 2 * 1024 * 1024
FIXED_MODEL = {"id": "text", "providerID": "studiolo-managed"}
READ = {"/api/info", "/api/provider", "/api/model", "/api/agent", "/api/session", "/api/event"}
READ_ITEM = re.compile(rf"/api/session/({SID})(?:/(?:message|context|todo))?\Z")
WRITE_ITEM = re.compile(rf"/api/session/({SID})/(prompt|model|agent)\Z")
META = {"limit", "order", "cursor", "location[directory]"}
SO_TIMEOUT = 3.0


class GateError(ValueError):
    pass


def need(check):
    if not check:
        raise GateError("proof unavailable")


def decode(data):
    def unique(pairs):
        result = dict(pairs)
        need(len(result) == len(pairs))
        return result
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: need(False))


def strict_path(path, kind, mode=None):
    p = Path(path)
    st = p.lstat()
    need(p.is_absolute() and p.resolve() == p and kind(st.st_mode)
         and st.st_uid == os.geteuid() and not st.st_mode & 0o022
         and (mode is None or stat.S_IMODE(st.st_mode) == mode))
    return p, st


def save(path, data):
    temp = path.with_name(".tmp-" + secrets.token_hex(16))
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, separators=(",", ":"), allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def auth(secret):
    return "Basic " + base64.b64encode(f"opencode:{secret}".encode()).decode()


def no_external_interface():
    routes = Path("/proc/net/route").read_text().splitlines()[1:]
    names = [line.split(":", 1)[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]]
    return names == ["lo"] and all(line.split()[0] == "lo" for line in routes if line.strip())


def enable_loopback():
    need(no_external_interface())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        buf = struct.pack("16sh14x", b"lo", 0)
        current = struct.unpack("16sh14x", fcntl.ioctl(sock, 0x8913, buf))[1]
        fcntl.ioctl(sock, 0x8914, struct.pack("16sh14x", b"lo", current | 1))


def model_config(base_url, model):
    return {"model": FIXED_MODEL["providerID"] + "/" + FIXED_MODEL["id"], "autoupdate": False,
        "automations": False, "share": "disabled", "permission": {"*": "deny"},
        "compaction": {"auto": False, "prune": False},
        "providers": {FIXED_MODEL["providerID"]: {
            "name": "Dedicated model", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": base_url},
            "models": {FIXED_MODEL["id"]: {"name": "Dedicated text", "modelID": model,
                "capabilities": {"tools": False, "input": ["text"], "output": ["text"]},
                "limit": {"context": 32768, "output": 8192}}}}},
        "plugins": ["-opencode.provider.ollama", "-opencode.provider.vllm", "-opencode.provider.lmstudio"]}


class InheritedModel(HTTPConnection):
    """A single pre-connected anonymous stream, not general socket/address authority."""
    def __init__(self, stream):
        super().__init__("fixed-operator-model", timeout=60)
        self.sock = stream
        self.sock.settimeout(60)
        self.lock = RLock()

    def connect(self):
        raise GateError("model stream closed; no reconnect")


def private_stream(fd):
    stream = socket.socket(fileno=fd)
    need(stream.family == socket.AF_UNIX and stream.type == socket.SOCK_STREAM
         and stream.getsockname() in ("", b"") and stream.getpeername() in ("", b""))
    os.set_inheritable(fd, False)
    return stream


def signature(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns)


class Broker:
    def __init__(self, root, port, secret, executable, executable_sig, project, configured, model):
        self.root, self.port, self.secret = root, port, secret
        self.exe, self.exe_sig = executable, executable_sig
        self.project, self.config = project, configured
        self.profile_sig = signature(configured.stat())
        self.model = model
        self.journal = root / "journal.json"
        self.journal_sig = None
        self.instance = secrets.token_hex(16)
        self.network = os.readlink("/proc/self/ns/net")
        self.child = None
        self.lock = RLock()
        self.mode, self.nonce = "held", None  # New authority never opens itself.
        self.inflight, self.models = 0, 0
        self.sessions = set()
        self.unresolved = {}
        self.completed = []

    def persist(self):
        try:
            save(self.journal, {"schema": 1, "instanceId": self.instance,
                 "mode": self.mode, "nonce": self.nonce, "inflight": self.inflight,
                 "openReceipts": self.unresolved, "completedReceipts": self.completed})
            _, st = strict_path(self.journal, stat.S_ISREG, 0o600)
            self.journal_sig = signature(st)
        except (OSError, ValueError):
            self.mode = "proof_lost"
            raise GateError("proof unavailable") from None

    def lost(self):
        with self.lock:
            self.mode = "proof_lost"
            with suppress(GateError):
                self.persist()

    def topology(self):
        try:
            need(self.mode != "proof_lost" and self.child is not None and self.child.poll() is None
                 and os.readlink(f"/proc/{self.child.pid}/ns/net") == self.network
                 and no_external_interface()
                 and signature(self.exe.stat()) == self.exe_sig
                 and signature(self.config.stat()) == self.profile_sig
                 and self.model.sock is not None
                 and signature(self.journal.lstat()) == self.journal_sig
                 and not Path("/etc/opencode").exists())
            if not self.models:
                need(not select.select([self.model.sock], [], [], 0)[0])
        except (GateError, OSError):
            self.lost()
            return False
        return True

    def upstream(self, method, path, raw=None, timeout=SO_TIMEOUT):
        con = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Authorization": self.secret, "Accept": "application/json"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        try:
            con.request(method, path, raw, headers)
            res = con.getresponse()
            data = res.read(LIMIT + 1)
            need(len(data) <= LIMIT)
            return res.status, data
        finally:
            con.close()

    def value(self, route):
        status, data = self.upstream("GET", route)
        need(status == 200)
        return decode(data)

    def new_request(self, sid, action):
        with self.lock:
            if not self.topology() or self.mode != "open" or self.inflight >= 8:
                return False
            if action == "create" and len(self.sessions) + self.inflight >= 128:
                return False
            if action == "prompt" and len(self.completed) + len(self.unresolved) >= 1024:
                return False  # Keep every accepted receipt, or stop admitting.
            if sid is not None:
                if sid not in self.sessions:
                    return False
                if sid in self.unresolved:
                    if self.models or not isinstance(self.unresolved[sid], str):
                        return False
                    try:
                        self.observe_receipts((sid,))
                    except (ValueError, OSError, HTTPException, TypeError, AttributeError):
                        self.lost()
                        return False
                    if sid in self.unresolved:
                        return False
            self.inflight += 1
            if action == "prompt":
                self.unresolved[sid] = None  # Transport/execution outcome not yet known.
            try:
                self.persist()
            except GateError:
                return False
            return True

    def admitted(self, sid, action, status, raw):
        with self.lock:
            self.inflight -= 1
            try:
                if action in ("create", "prompt"):
                    need(status == 200)
                    result = decode(raw)
                    row = result.get("data") if isinstance(result, dict) else None
                    need(isinstance(row, dict) and isinstance(row.get("id"), str))
                    if action == "create":
                        name = row["id"]
                        need(re.fullmatch(SID, name) and name not in self.sessions and
                             row.get("location", {}).get("directory") == str(self.project))
                        self.sessions.add(name)
                    else:
                        need(row.get("sessionID") == sid and row.get("type") == "user" and
                             re.fullmatch(INBOX, row["id"]))
                        self.unresolved[sid] = row["id"]
                else:
                    need(status == 204)
                self.persist()
            except (ValueError, TypeError, AttributeError, RecursionError):
                self.lost()
                return False
        return True

    @staticmethod
    def exact_completion(rows, receipt):
        if not isinstance(rows, list) or len(rows) > 100 or not all(isinstance(x, dict) for x in rows):
            raise GateError("proof unavailable")
        hits = [i for i, row in enumerate(rows) if row.get("type") == "user" and row.get("id") == receipt]
        need(len(hits) <= 1)
        if not hits:
            return False
        last = None
        for row in reversed(rows[:hits[0]]):
            if row.get("type") == "assistant":
                last = row
                continue
            need(row.get("type") == "idle")
            outcome = row.get("outcome")
            need(outcome in ("failed", "interrupted", "succeeded"))
            if outcome == "succeeded":
                need(last is not None and type(last.get("time", {}).get("completed")) is int)
            return str(outcome)
        return None

    def observe_receipts(self, sessions):
        for sid in sessions:
            receipt = self.unresolved[sid]
            need(isinstance(receipt, str))
            status = self.value(f"/api/session/{sid}/message?order=desc&limit=100")
            if outcome := self.exact_completion(status.get("data"), receipt):
                del self.unresolved[sid]
                self.completed.append({"session": sid, "receipt": receipt, "outcome": outcome})

    def idle(self):
        # Called under the same lock as admission. Recompute; never cache idle.
        if not self.topology() or self.mode != "held" or self.inflight or self.models:
            return False
        try:
            info = self.value("/api/info")
            need(info["version"] == VERSION and info["pid"] == self.child.pid)
            self.observe_receipts(tuple(self.unresolved))
            self.persist()
            running = self.value("/api/session/active")
            need(isinstance(running.get("data"), dict))
            return not self.unresolved and not running["data"] and self.topology()
        except (GateError, OSError, HTTPException, RecursionError, TypeError, KeyError, AttributeError):
            self.lost()
            return False

    def control(self, command, nonce):
        with self.lock:
            topo = self.topology()
            ok = True
            if command == "hold":
                if not topo or (self.mode == "held" and self.nonce not in (None, nonce)):
                    ok = False
                else:
                    self.mode, self.nonce = "held", nonce
                    self.persist()
            elif command == "release":
                ok = self.mode == "held" and self.nonce == nonce and self.idle()
                if ok:
                    self.mode, self.nonce = "open", None
                    self.persist()
            idle = self.idle()
            return {"schema": 1, "ok": ok, "scope": SCOPE, "instanceId": self.instance,
                    "pid": os.getpid(), "providerPid": self.child.pid if self.child else None,
                    "publishedAt": time.time(), "nonce": self.nonce, "mode": self.mode,
                    "admitting": self.mode == "open", "held": self.mode != "open", "idle": idle,
                    "inflight": self.inflight, "pendingReceipts": len(self.unresolved),
                    "completedReceipts": len(self.completed)}


class Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass  # No headers, paths, session titles or provider credentials in logs.

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def raw(self, status, body, mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def deny(self, status, code):
        self.raw(status, json.dumps({"code": code}).encode())

    def body(self):
        lengths = self.headers.get_all("Content-Length") or []
        need(len(lengths) == 1 and re.fullmatch(r"[0-9]{1,7}", lengths[0]))
        count = int(lengths[0])
        need(0 < count <= LIMIT and self.headers.get("Transfer-Encoding") is None)
        data = self.rfile.read(count)
        need(len(data) == count)
        return data


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        fault = sys.exc_info()[1]
        if not isinstance(fault, (ConnectionError, TimeoutError)) and hasattr(self, "gate"):
            self.gate.lost()


def public_handler(gate, client_secret):
    class Public(Quiet):
        def check(self):
            authz = self.headers.get_all("Authorization") or []
            if len(authz) != 1 or not compare_digest(authz[0].encode("latin-1"), client_secret.encode()):
                self.deny(401, "unauthorized")
                return None
            if (self.headers.get("Upgrade") or self.headers.get("Transfer-Encoding")
                    or not self.path.startswith("/") or self.path.startswith("//")):
                self.deny(404, "not_admitted")
                return None
            try:
                p = urlsplit(self.path)
                need(not p.scheme and not p.netloc and not p.fragment)
                params = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
                query = dict(params)
                need(len(query) == len(params) and set(query) <= META and
                     all(len(x) <= 1024 for x in query.values()) and
                     query.pop("location[directory]", str(gate.project)) == str(gate.project))
                need(query.get("order", "desc") in ("asc", "desc")
                     and re.fullmatch(r"(?:[1-9][0-9]?|100)", query.get("limit", "1")))
                return p.path, query
            except (GateError, ValueError):
                self.deny(404, "not_admitted")
                return None

        def do_GET(self):
            got = self.check()
            if not got:
                return
            route, query = got
            if route not in READ and READ_ITEM.fullmatch(route) is None:
                return self.deny(404, "not_admitted")
            with gate.lock:
                if not gate.topology():
                    return self.deny(503, "gateway_proof_lost")
            if route == "/api/info":
                return self.raw(200, json.dumps({"version": VERSION}).encode())
            if route == "/api/event" and not query:
                con = HTTPConnection("127.0.0.1", gate.port, timeout=None)
                try:
                    con.request("GET", route, headers={"Authorization": gate.secret, "Accept": "text/event-stream"})
                    response = con.getresponse()
                    if response.status != 200 or "text/event-stream" not in response.headers.get("Content-Type", ""):
                        return self.deny(502, "event_stream_unavailable")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    while line := response.readline(65536):
                        self.wfile.write(line)
                        self.wfile.flush()
                except (OSError, HTTPException):
                    pass
                finally:
                    con.close()
                return
            query["location[directory]"] = str(gate.project)
            try:
                code, raw = gate.upstream("GET", route + "?" + urlencode(query))
                return self.raw(code, raw) if code == 200 else self.deny(code, "read_unavailable")
            except (GateError, OSError, HTTPException):
                return self.deny(502, "read_unavailable")

        def do_POST(self):
            got = self.check()
            if not got:
                return
            route, query = got
            parsed = WRITE_ITEM.fullmatch(route)
            if query or (route != "/api/session" and not parsed):
                return self.deny(404, "not_admitted")
            sid, mode = parsed.groups() if parsed else (None, "create")
            try:
                body = decode(self.body())
                need(isinstance(body, dict))
                if mode == "create":
                    need(set(body) <= {"location"} and body.get("location", {"directory": str(gate.project)})
                         == {"directory": str(gate.project)})
                    body = {"title": "Studiolo managed session", "location": {"directory": str(gate.project)}}
                elif mode == "prompt":
                    need(set(body) == {"text"} and isinstance(body["text"], str)
                         and 0 < len(body["text"].encode()) <= 64 * 1024)
                elif mode == "model":
                    need(body == {"model": FIXED_MODEL})
                else:
                    need(body == {"agent": "build"})
            except (ValueError, RecursionError, UnicodeError):
                return self.deny(400, "restricted_profile")
            if not gate.new_request(sid, mode):
                return self.deny(503, "gateway_held_or_busy")
            try:
                dest = route + "?" + urlencode({"location[directory]": str(gate.project)})
                status, raw = gate.upstream("POST", dest, json.dumps(body).encode(), timeout=10)
                if gate.admitted(sid, mode, status, raw):
                    return self.raw(status, raw)
            except (GateError, OSError, HTTPException):
                gate.lost()
            return self.deny(503, "gateway_proof_lost")

    return Public


def model_handler(gate, model):
    class Model(Quiet):
        # This loopback bridge is unreachable outside the *inner* namespace.
        # No caller-selected network endpoint, HTTP route, secrets or tools.
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                return self.deny(404, "not_admitted")
            try:
                data = self.body()
                req = decode(data)
                need(isinstance(req, dict) and req.get("model") == model and not req.get("tools"))
            except (ValueError, OSError, RecursionError):
                gate.lost()
                return self.deny(503, "model_proof_lost")
            with gate.lock:
                if not gate.topology() or not gate.unresolved:
                    gate.lost()  # No explained worker; never claim global idle.
                    return self.deny(503, "model_proof_lost")
                gate.models += 1
            con = gate.model
            try:
                with con.lock:
                    con.request("POST", "/v1/chat/completions", data, {"Content-Type": "application/json"})
                    res = con.getresponse()
                    need(res.status == 200 and not res.will_close)
                    mime = res.headers.get("Content-Type", "application/json")
                    need(mime.startswith(("text/event-stream", "application/json")))
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.end_headers()
                    if mime.startswith("text/event-stream"):
                        while part := res.readline(65536):
                            self.wfile.write(part)
                            self.wfile.flush()
                    else:
                        data = res.read(LIMIT + 1)
                        need(len(data) <= LIMIT)
                        self.wfile.write(data)
            except (ValueError, OSError, HTTPException):
                con.close()
                gate.lost()
            finally:
                with gate.lock:
                    gate.models -= 1

    return Model


def control_loop(gate, stream):
    # Only the operator that supplied the pre-connected descriptor speaks here.
    # EOF, truncation, or credential loss never releases a held gateway.
    try:
        cred = stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, uid, _ = struct.unpack("3i", cred)
        need(uid == os.geteuid())
        with stream.makefile("rwb", buffering=0) as io:
            while raw := io.readline(513):
                need(raw.endswith(b"\n") and len(raw) <= 512)
                value = decode(raw)
                need(isinstance(value, dict) and value.get("command") in ("status", "hold", "release"))
                command, nonce = value["command"], value.get("nonce")
                need((command == "status" and set(value) == {"command"}) or
                     (command != "status" and set(value) == {"command", "nonce"}
                      and isinstance(nonce, str) and re.fullmatch(HEX, nonce)))
                reply = gate.control(command, nonce)
                stream.sendall(json.dumps(reply, allow_nan=False).encode() + b"\n")
    except (ValueError, OSError, RecursionError):
        pass
    finally:
        gate.lost()
        stream.close()


def adopt_socket(server, fd):
    server.socket.close()
    server.socket = socket.socket(fileno=fd)
    return server


def serve(args):
    # Public TCP listener was inherited from a *different* network namespace.
    enable_loopback()
    need(os.readlink("/proc/self/ns/net") != args.hostnet and not Path("/etc/opencode").exists())
    home = args.state / "private-profile"
    home.mkdir(mode=0o700)
    project = home / "workspace"
    project.mkdir(mode=0o700)
    config = home / "opencode.json"
    client_secret_file, _ = strict_path(args.client_secret, stat.S_ISREG, 0o600)
    client_secret = client_secret_file.read_text().strip()
    need(re.fullmatch(r"[A-Za-z0-9_-]{32,128}", client_secret))
    model_stream = InheritedModel(private_stream(args.model_fd))
    control_stream = private_stream(args.control_fd)
    binary, meta = strict_path(args.opencode, stat.S_ISREG)
    with binary.open("rb") as f:
        need(compare_digest(hashlib_file(f), args.sha256))
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        inner = reserved.getsockname()[1]
    upstream_secret = secrets.token_urlsafe(48)
    model = QuietServer(("127.0.0.1", 0), Quiet)
    save(config, model_config(f"http://127.0.0.1:{model.server_port}/v1", args.model))
    gate = Broker(args.state, inner, auth(upstream_secret), binary, signature(meta), project, config, model_stream)
    model.gate = gate
    gate.persist()
    model.RequestHandlerClass = model_handler(gate, args.model)
    home_env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "TMPDIR": str(home),
                "OPENCODE_CONFIG": str(config), "OPENCODE_PASSWORD": upstream_secret,
                **{"XDG_" + k + "_HOME": str(home / k.lower()) for k in ("CONFIG", "DATA", "STATE", "CACHE")},
                **{"OPENCODE_DISABLE_" + k: "1" for k in ("MODELS_FETCH", "DEFAULT_PLUGINS", "AUTOUPDATE",
                                                           "PROJECT_CONFIG", "CLAUDE_CODE")}}
    try:
        gate.child = subprocess.Popen([str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(inner)],
                                      cwd=project, env=home_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                info = gate.value("/api/info")
                need(info["version"] == VERSION and info["pid"] == gate.child.pid)
                ready = gate.value("/api/session/active")
                need(ready.get("data") == {})
                break
            except (GateError, OSError, HTTPException, ValueError, KeyError, AttributeError):
                if gate.child.poll() is not None:
                    raise GateError("upstream exited") from None
                time.sleep(.1)
        else:
            raise GateError("required active-session endpoint not available")
        public = adopt_socket(QuietServer(("127.0.0.1", 0), public_handler(gate, auth(client_secret)),
                                         bind_and_activate=False), args.front)
        public.gate = gate
        Thread(target=model.serve_forever, daemon=True).start()
        Thread(target=control_loop, args=(gate, control_stream), daemon=True).start()
        save(args.state / "ready.json", {"schema": 1, "mode": "held", "port": public.socket.getsockname()[1],
                                         "upstreamPortForIsolationCheck": inner,
                                         "project": str(project), "scope": SCOPE})
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        try:
            public.serve_forever()
        finally:
            public.server_close()
            model_stream.close()
            control_stream.close()
    finally:
        gate.lost()
        if gate.child is not None and gate.child.poll() is None:
            gate.child.terminate()
            try:
                gate.child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                gate.child.kill()
                gate.child.wait()


def hashlib_file(file):
    h = sha256()
    for block in iter(lambda: file.read(1024 * 1024), b""):
        h.update(block)
    return h.hexdigest()


def launch(args):
    need(sys.platform == "linux" and args.state.is_absolute() and not Path("/etc/opencode").exists())
    state, _ = strict_path(args.state, stat.S_ISDIR, 0o700)
    need(not any(state.iterdir()))
    need(re.fullmatch(r"[a-f0-9]{64}", args.sha256) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", args.model))
    front = socket.socket()
    front.bind(("127.0.0.1", args.port))
    front.listen(32)
    control, model = private_stream(args.control_fd), private_stream(args.model_fd)
    for s in (front, control, model):
        s.set_inheritable(True)
    argv = ["/usr/bin/unshare", "-Urn", "--", sys.executable, "-IB", str(Path(__file__).resolve()), "_serve",
            "--state", str(state), "--opencode", str(args.opencode), "--sha256", args.sha256,
            "--model", args.model, "--client-secret", str(args.client_secret),
            "--hostnet", os.readlink("/proc/self/ns/net"), "--front", str(front.fileno()),
            "--control-fd", str(control.fileno()), "--model-fd", str(model.fileno())]
    os.execve(argv[0], argv, {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("serve", "_serve"))
    for key in ("state", "opencode", "client-secret"):
        p.add_argument("--" + key, required=True, type=Path)
    p.add_argument("--sha256", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--hostnet")
    p.add_argument("--front", type=int)
    p.add_argument("--control-fd", required=True, type=int)
    p.add_argument("--model-fd", required=True, type=int)
    args = p.parse_args()
    os.umask(0o077)
    try:
        if args.action == "serve":
            launch(args)
        else:
            need(args.front is not None and args.hostnet is not None)
            serve(args)
    except KeyboardInterrupt:
        return 0
    except (GateError, OSError, ValueError, HTTPException, subprocess.SubprocessError):
        print("OpenCode broker unavailable; admission remains closed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
