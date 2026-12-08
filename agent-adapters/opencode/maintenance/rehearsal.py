#!/usr/bin/env python3
"""Real pinned upstream and broker. Run via unshare -Urn in an isolated Linux test parent."""
import argparse
from contextlib import suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

from broker import auth, enable_loopback, hashlib_file, VERSION

FIRST = "fixture before hold"
SECOND = "fixture after release"


class Model(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_):
        pass

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data["model"]
        # Older turns are in context; only the newest user message gates this call.
        user = next((m for m in reversed(data.get("messages", [])) if m.get("role") == "user"), {})
        key = next((k for k in self.server.seen if k in json.dumps(user)), None)
        if key:
            self.server.seen[key].set()
            assert self.server.release[key].wait(25)
        result = {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion.chunk", "model": model,
                  "created": 1796750000}
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "receipt for " + (key or "title")},
                          "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 4, "completion_tokens": 15, "total_tokens": 19}},
        ]
        sse = "".join("data: " + json.dumps(result | chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length",str(len(sse.encode())))
        self.end_headers()
        self.wfile.write(sse.encode())


class AttachedModel:
    def __init__(self, stream):
        self.seen={key:Event() for key in (FIRST,SECOND)}
        self.release={key:Event() for key in self.seen}
        self.stream = stream
        Thread(target=self.run,daemon=True).start()

    def run(self):
        with suppress(OSError):
            Model(self.stream, (), self)

def wait(check, budget=14, msg="fixture deadline"):
    deadline = monotonic() + budget
    while monotonic() < deadline:
        if x := check():
            return x
        sleep(.1)
    raise AssertionError(msg)


def request(port, method, url, body=None, key=None):
    con = HTTPConnection("127.0.0.1",port,timeout=8)
    heads = {"Content-Type":"application/json"}
    if key:
        heads["Authorization"] = auth(key)
    try:
        con.request(method,url,json.dumps(body).encode() if body is not None else None,heads)
        r = con.getresponse()
        data = r.read()
        return r.status, json.loads(data) if data else {}
    finally:
        con.close()


def controller(stream, inp, command, nonce=None):
    request = {"command":command, **({"nonce":nonce} if nonce else {})}
    stream.sendall(json.dumps(request).encode()+b"\n")
    return json.loads(inp.readline())


def run(fixture, binary, pin, fault):
    with binary.open("rb") as f:
        assert hashlib_file(f)==pin, "pinned upstream binary does not match"
    enable_loopback()
    model_pair, model_fd = socket.socketpair()
    ctl_pair, ctl_fd = socket.socketpair()
    ctl_pair.settimeout(8)
    inp = ctl_pair.makefile("r",encoding="utf-8")
    model = AttachedModel(model_pair)
    secret = uuid4().hex
    access = fixture/"agent.secret"
    access.write_text(secret)
    access.chmod(0o600)
    root = fixture/"single"
    root.mkdir(mode=0o700)
    broker = Path(__file__).resolve().with_name("broker.py")
    p = subprocess.Popen([sys.executable,"-IB",str(broker),"serve","--state",str(root),
        "--opencode",str(binary),"--sha256",pin,"--client-secret",str(access),
        "--model-fd",str(model_fd.fileno()),"--control-fd",str(ctl_fd.fileno()),"--model","fixture-model"],
        cwd=fixture,pass_fds=(model_fd.fileno(),ctl_fd.fileno()))
    model_fd.close()
    ctl_fd.close()
    try:
        ready=root/"ready.json"
        def started():
            assert p.poll() is None, "broker rejected topology/version"
            return ready.is_file()
        wait(started,20,"Broker did not start")
        info=json.loads(ready.read_text())
        port,inner=info["port"],info["upstreamPortForIsolationCheck"]
        assert port!=inner, "loopback ephemeral collision; rerun"
        try:
            with socket.create_connection(("127.0.0.1",inner),timeout=.3):
                raise AssertionError("upstream listener escaped the private namespace")
        except OSError:
            pass
        phase1=uuid4().hex
        def ctl(cmd, nonce=None):
            return controller(ctl_pair,inp,cmd,nonce)
        def pub(method,path,data=None):
            return request(port,method,path,data,secret)
        assert pub("GET","/api/info")[1]=={"version":VERSION}
        assert request(port,"GET","/api/info")[0]==401
        assert pub("POST","/api/pair",{})[0] in (400,404)
        assert pub("GET","/")[0]==404  # no Web UI / TUI pairing/origin
        assert pub("POST","/api/session",{})[0]==503
        first=ctl("hold",phase1)
        assert first["ok"] and first["held"] and first["idle"],first
        assert ctl("release",phase1)["admitting"]
        code,result=pub("POST","/api/session",{})
        assert code==200,(code,result)
        sid=result["data"]["id"]
        route=f"/api/session/{sid}"
        # Canonical and alternative actions; no macro/synthetic/job/exec routes at any phase.
        for method,path,args in [
            ("POST",route+"/command",{}),("POST",route+"/synthetic",{}),("POST",route+"/shell",{}),
            ("POST",route+"/compact",{}),("POST",f"/api/experimental/session/{sid}/skill",{}),
            ("POST","/api/experimental/automation",{}),("POST",f"/session/{sid}/prompt_async",{}),
            ("POST","/api/reload",{}),("GET","/api/experimental/pty",None),
            ("GET","/auth/connect/example",None),("GET","/global/event",None)]:
            assert pub(method,path,args)[0]==404,(method,path)
        assert pub("POST",route+"/prompt",{"text":"forbidden extras","files":[{"uri":"file:///tmp/x"}]})[0]==400
        status,r=pub("POST",route+"/prompt",{"text":FIRST})
        assert status==200,(status,r)
        first_id=r["data"]["id"]
        assert model.seen[FIRST].wait(6),"genuine upstream not executing"
        held=uuid4().hex
        status=ctl("hold",held)
        assert status["ok"] and not status["idle"] and status["pendingReceipts"]==1,status
        assert pub("POST",route+"/prompt",{"text":"reject under hold"})[0]==503
        assert pub("POST","/api/session",{})[0]==503
        assert pub("POST",route+"/model",{"model":{"providerID":"studiolo-managed","id":"text"}})[0]==503
        assert not ctl("release",uuid4().hex)["ok"]
        assert not ctl("release",held)["ok"], "may not reopen while accepted turn has no receipt"
        sleep(.4)
        model.release[FIRST].set()
        drained=wait(lambda: (r if (r:=ctl("status"))["idle"] else None),msg="No actual drain/receipt evidence")
        assert drained["nonce"]==held and drained["completedReceipts"]==1 and drained["pendingReceipts"]==0
        messages=pub("GET",route+"/message")[1]["data"]
        assert any(x.get("id")==first_id and x.get("type")=="user" for x in messages)
        assert "receipt for "+FIRST in json.dumps(messages)
        assert ctl("release",held)["admitting"]
        status,r=pub("POST",route+"/prompt",{"text":SECOND})
        assert status==200 and model.seen[SECOND].wait(8),(status,r)
        second_id=r["data"]["id"]
        assert second_id!=first_id
        next_hold=uuid4().hex
        assert not ctl("hold",next_hold)["idle"]
        model.release[SECOND].set()
        status=wait(lambda:(r if (r:=ctl("status"))["idle"] else None),msg="Second receipt did not settle")
        assert status["completedReceipts"]==2
        # Listener/profile authority lost; same nonce cannot reopen, even if a stale idle sample exists.
        assert os.readlink(f"/proc/{status['providerPid']}/ns/net") != os.readlink("/proc/self/ns/net")
        journal=root/"journal.json"
        assert {r["receipt"] for r in json.loads(journal.read_text())["completedReceipts"]}=={first_id,second_id}
        if fault=="provider":
            assert Path(os.readlink(f"/proc/{status['providerPid']}/exe")) == binary
            os.kill(status["providerPid"],15)
        elif fault=="model":
            model_pair.shutdown(socket.SHUT_RDWR)
        elif fault=="journal":
            journal.unlink()
        else:
            ctl_pair.shutdown(socket.SHUT_RDWR)
        if fault=="control":
            wait(lambda: json.loads(journal.read_text())["mode"]=="proof_lost", msg="Control EOF not detected")
        else:
            wait(lambda: (r if (r:=ctl("status"))["mode"]=="proof_lost" else None), msg=f"{fault} loss not detected")
            lost=ctl("release",next_hold)
            assert not lost["ok"] and not lost["idle"]
        assert pub("POST","/api/session",{})[0]==503
        assert (root/"journal.json").is_file()
        print(f"PASS: raw OpenCode isolated; alternate routes denied; exact receipts survive hold; {fault} loss stays closed.")
    finally:
        for f in model.release.values():
            f.set()
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        inp.close()
        ctl_pair.close()
        model_pair.close()


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("--fault", choices=("provider", "model", "journal", "control"), default="provider")
    options=parser.parse_args()
    binary=options.binary.resolve(strict=True)
    if not __debug__:
        parser.error("Assertions must be enabled")
    with TemporaryDirectory(prefix="stud-opencode-") as scratch:
        run(Path(scratch),binary,options.sha256,options.fault)
