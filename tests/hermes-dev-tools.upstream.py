"""Optional integration with an UNMODIFIED upstream Hermes Agent checkout (v0.23.6).

Run from repo root with STUDIOLO_QA_HERMES_SOURCE and STUDIOLO_QA_HERMES_PYTHON
pointing to the official source release and its isolated Python/MCP environment;
Core dependencies go in the invoking interpreter. Needs a disposable PostgreSQL DB
fixture@127.0.0.1/studiolo_m2_hermes and STUDIOLO_DEV_AGENT_TOOLS/DEV_INBOX.
Exercises Hermes' actual Skill lookup, MCP discovery and registry call (no paid model).
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def child(wid):
    # These are upstream Hermes product entry points, NOT test doubles.
    from tools.mcp.discovery import discover_mcp_tools
    from tools.mcp.lifecycle import shutdown_mcp_servers
    from tools.registry import registry
    from tools.skills_tool import find_all_skills

    prefix = "mcp__studiolo_dev__"
    wanted = {"ticket_list", "ticket_get", "ticket_create", "ticket_note", "workspace_graph", "workspace_receipts", "workspace_propose"}
    names = set(discover_mcp_tools(["studiolo_dev"]))
    try:
        assert {prefix + n for n in wanted} == names, ("activated tool names", sorted(names))
        skill_names = {s["name"] for s in find_all_skills()}
        assert {"studiolo-dev-inbox", "studiolo-dev-workspace"} <= skill_names, ("skill lookup", sorted(skill_names))
        print("Hermes: seven scoped tools and both native skills discovered", flush=True)

        def call(name, args):
            response = json.loads(registry.dispatch(prefix + name, args))
            assert "result" in response, response
            return json.loads(response["result"])
        write = {"requestKey":str(uuid4()), "title":"Hermes upstream integration"}
        t = call("ticket_create", write)
        assert call("ticket_create", write) == t
        n = call("ticket_note", {"requestKey":str(uuid4()), "ticketId":t["ticketId"], "expectedRevision":1, "note":"typed tool"})
        assert n["revision"] == 2
        assert call("ticket_get", {"ticketId":t["ticketId"]})["ticket"]["authorName"] == "Hermes upstream QA"
        assert call("ticket_list", {})["counts"]["pending"] == 1
        node = {"id":str(uuid4()),"title":"Review","prompt":"Review the fixture","sourceTicketId":t["ticketId"]}
        target = {"workspaceId":wid,"generation":1}
        proposal = target | {"expectedRevision":0, "requestKey":str(uuid4()), "nodes":[node]}
        assert call("workspace_propose", proposal)["revision"] == 1
        assert call("workspace_propose", proposal)["revision"] == 1
        assert call("workspace_graph", target)["nodes"][0]["id"] == node["id"]
        assert call("workspace_receipts", target)["nodes"][0]["attempts"] == []
        print("Hermes native registry: seven tools exercised, create/proposal retries stable, no dispatch", flush=True)
    finally:
        shutdown_mcp_servers()


def main():
    from sqlalchemy.engine import make_url
    import httpx
    here = Path(__file__).resolve()
    repo = here.parents[1]
    url = make_url(os.environ["DATABASE_URL"])
    if (url.get_backend_name() != "postgresql" or url.username != "fixture" or url.host != "127.0.0.1"
            or url.database != "studiolo_m2_hermes" or url.query or os.getenv("STUDIOLO_MODE") != "core"):
        raise RuntimeError("Run only on a dedicated loopback fixture Core")
    upstream = Path(os.environ["STUDIOLO_QA_HERMES_SOURCE"]).resolve(strict=True)
    py = Path(os.environ["STUDIOLO_QA_HERMES_PYTHON"]).absolute()  # keep venv executable, not its system symlink
    with tempfile.TemporaryDirectory(prefix="studiolo-hermes-upstream-") as d:
        root = Path(d)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen([sys.executable,"-m","uvicorn","app.main:app","--host","127.0.0.1",
                                 "--port",str(port),"--no-access-log"], cwd=repo/"backend")
        try:
            with httpx.Client(base_url=base, trust_env=False, timeout=20) as http:
                for _ in range(150):
                    if proc.poll() is not None:
                        raise RuntimeError("Fixture Core stopped")
                    try:
                        if http.get("/api/health").is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(.2)
                result = http.post("/api/v1/auth/register", json={"username":"qa_"+uuid4().hex[:16],"password":secrets.token_urlsafe(28)})
                result.raise_for_status()
                http.headers["Authorization"] = "Bearer " + result.json()["access_token"]
                def create(path, data):
                    r = http.post(path, json=data)
                    r.raise_for_status()
                    return r.json()
                aid = create("/api/v1/agents", {"name":"Hermes upstream QA"})["id"]
                node = create("/api/v1/fleet/nodes", {"name":"upstream tools fixture"})["node"]["id"]
                project = create("/api/v1/fleet/dev/projects", {"name":"qa", "repoKey":"git:fixture/upstream"})["id"]
                wid = create("/api/v1/fleet/dev/workspaces", {"name":"QA","projectId":project,"clientKey":"upstream",
                             "desiredNodeId":node,"desiredBaseSha":"a"*40})["id"]
                grant = create("/api/v1/agent/dev-tools/grants", {"agentId":aid,"devWorkspaceIds":[wid],
                               "scopes":["ticket:read","ticket:create","ticket:note","workspace:draft:write",
                                         "workspace:graph:read","workspace:receipt:read"]})
                config = root/"grant.json"
                config.touch(mode=0o600)
                config.write_text(json.dumps({"coreUrl":base, "token":grant["token"]}), encoding="utf-8")
                profile = root/"ordinary"
                shutil.copytree(repo/"agent-adapters/hermes/skills", profile/"skills")
                (profile/"config.yaml").write_text(json.dumps({"mcp_servers":{"studiolo_dev":{
                    "command":sys.executable,"args":["-I",str(repo/"agent-adapters/hermes/dev_tools_mcp.py"),str(config)]}}}))
                env = {"HOME":d,"PATH":os.environ["PATH"],"LANG":"C.UTF-8","HERMES_HOME":str(profile),
                       "PYTHONPATH":str(upstream),"NO_PROXY":"127.0.0.1,localhost","PYTHONUNBUFFERED":"1"}
                subprocess.run([py, here, "--hermes", wid],env=env,cwd=root,check=True,timeout=90)
                http.delete("/api/v1/agent/dev-tools/grants/"+grant["id"]).raise_for_status()
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--hermes":
        child(sys.argv[2])
    else:
        main()
