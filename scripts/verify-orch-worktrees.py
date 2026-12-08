#!/usr/bin/env python3
"""D01/D02 smoke: real local HTTP, Fleet WS, Core/Node and Git; no provider account."""

import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import uvicorn


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "agent-node")]


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


async def validate(tmp: Path, *, outbox: bool = False, registered: bool = False,
                   postgres_url: str | None = None) -> dict:
    if postgres_url:
        from sqlalchemy.engine import make_url
        parsed = make_url(postgres_url)
        if (parsed.drivername != "postgresql+psycopg" or parsed.host not in {"127.0.0.1", "::1"}
                or parsed.query or not (parsed.database or "").startswith("studiolo_test_")):
            raise ValueError("The smoke test requires a fresh studiolo_test_* PostgreSQL database on loopback")
    os.environ.update(
        STUDIOLO_MODE="core" if postgres_url else "local", STUDIOLO_ORCH_DISPATCH="1", ALLOW_REGISTRATION="true",
        STUDIOLO_ORCH_OUTBOX="1" if outbox else "0",
        STUDIOLO_SESSION_EVENTS="off", DATABASE_URL=postgres_url or f"sqlite:///{(tmp / 'core.db').as_posix()}",
        JWT_SECRET=token_hex(32),
    )
    from app import runtime_mode
    from app.database import Base, SessionLocal, engine
    from app.fleet.hub import fleet_hub
    from app.main import app
    from app.orch.outbox import run_dispatch_worker
    from agent_node.adapters.base import AdapterProbe
    from agent_node.config import DirectTransferConfig, NodeConfig
    from agent_node.daemon import AgentNodeDaemon
    from agent_node.worktree import project_identity

    if postgres_url:
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import inspect, text

        with engine.connect() as connection:
            if inspect(connection).get_table_names():
                raise RuntimeError("Refusing to mutate a non-empty PostgreSQL database")
            can_bypass = connection.scalar(text(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ))
            if can_bypass is not False:
                raise RuntimeError("A non-superuser role subject to RLS is required")
        alembic = Config(str(ROOT / "backend" / "alembic.ini"))
        alembic.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
        command.upgrade(alembic, "head")
    else:
        # This temporary SQLite database tests API/Fleet behavior, not RLS.
        runtime_mode.runtime_config = replace(runtime_mode.runtime_config, mode="core")
        Base.metadata.create_all(engine)

    repo = tmp / "test-repo"
    repo.mkdir()
    no_hooks = tmp / "no-hooks"
    no_hooks.mkdir()
    git(repo, "-c", "init.templateDir=", "init", "-q")
    (repo / "shared.txt").write_text("ORIGINAL", encoding="utf-8")
    git(repo, "add", "shared.txt")
    git(repo, "-c", "user.name=M1 Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={no_hooks}", "commit", "-qm", "test baseline")
    git(repo, "remote", "add", "origin", "https://example.invalid/studiolo/worktree-smoke.git")
    base = git(repo, "rev-parse", "HEAD")
    saved = (git(repo, "status", "--porcelain=v1"), git(repo, "write-tree"))

    class FileWriterAdapter:
        provider = "codex"
        supports_orch_worktree = True

        def __init__(self):
            self.sessions = {}
            self.writes = []

        async def probe(self):
            return AdapterProbe(provider="codex", version="isolated acceptance fixture", status="ready", capabilities=())

        async def open_orch_session(self, *, cwd):
            sid = uuid4().hex
            self.sessions[sid] = Path(cwd)
            return {"sessionId": sid, "cwd": cwd, "provider": self.provider}

        async def rename_session(self, **_):
            return None

        async def send_prompt(self, *, session_id, text, request_id, emit, **_):
            target = self.sessions[session_id] / "shared.txt"
            assert target.read_text(encoding="utf-8") == "ORIGINAL"
            target.write_text(text, encoding="utf-8")
            self.writes.append(request_id)
            await emit({"type": "Accepted", "sessionId": session_id, "runId": request_id})
            await emit({"type": "Completed", "sessionId": session_id, "runId": request_id})

    adapter = FileWriterAdapter()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        running = None
        stop_worker = asyncio.Event()
        worker = asyncio.create_task(run_dispatch_worker(SessionLocal, stop_worker)) if outbox else None
        try:
            while not server.started:
                if serving.done():
                    serving.result()
                await asyncio.sleep(0.02)
            async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=40) as client:
                login = (await client.post("/api/v1/auth/register", json={
                    "username": "fixture", "password": token_hex(16),
                })).raise_for_status().json()
                headers = {"Authorization": f"Bearer {login['access_token']}"}
                node = (await client.post("/api/v1/fleet/nodes", headers=headers, json={
                    "name": "M1 temporary node", "platform": "windows" if os.name == "nt" else "linux",
                })).raise_for_status().json()
                node_id, workspace = (node["node"][key] for key in ("id", "workspaceId"))
                config = NodeConfig(origin, node["nodeToken"], (repo,), DirectTransferConfig(enabled=False),
                                    orch_dispatch_enabled=True)
                daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp / "node-state")
                running = asyncio.create_task(daemon.run_once())
                while await fleet_hub.get_online_node(workspace, node_id) is None:
                    if running.done():
                        running.result()
                    await asyncio.sleep(0.04)

                binding, registered_repo_key = {}, None
                if registered:
                    registered_repo_key = project_identity(repo, (repo,))["projectKey"]
                    project = (await client.post("/api/v1/fleet/dev/projects", headers=headers, json={
                        "name": "Fixture project", "repoKey": registered_repo_key,
                    })).raise_for_status().json()
                    development_workspace = (await client.post("/api/v1/fleet/dev/workspaces", headers=headers, json={
                        "name": "Fixture workspace", "clientKey": "worktree-smoke", "projectId": project["id"],
                        "desiredNodeId": node_id, "desiredBaseSha": base,
                    })).raise_for_status().json()
                    binding = {"devWorkspaceId": development_workspace["id"],
                               "workspaceGeneration": development_workspace["generation"]}

                run = (await client.post("/api/v1/fleet/orch/runs", headers=headers, json={
                    "title": "Two isolation fixtures", "defaultNodeId": node_id,
                    "tasks": [
                        {"key": k, "title": k, "provider": "codex", "baseSha": base,
                         "payload": {"cwd": str(repo), "prompt": content}, **binding}
                        for k, content in (("alpha", "ALPHA"), ("bravo", "BRAVO"))
                    ],
                })).raise_for_status().json()
                for _ in range(100):
                    tree = (await client.get(f"/api/v1/fleet/orch/runs/{run['id']}",
                                             headers=headers)).raise_for_status().json()
                    if tree["run"]["status"] != "running":
                        break
                    await asyncio.sleep(0.08)
                assert tree["run"]["status"] == "succeeded", tree
                tasks = {task["key"]: task for task in tree["tasks"]}
                receipts = {key: task["dispatches"][0] for key, task in tasks.items()}
                assert all(len(task["dispatches"]) == 1 for task in tasks.values())
                if outbox:
                    assert all(r["deliveryState"] == "finished" and r["deliveryFence"] == 1
                               and r["operationId"] == r["id"] for r in receipts.values())
                for key, receipt in receipts.items():
                    assert receipt["status"] == "succeeded" and receipt["baseSha"] == base
                    cwd = Path(receipt["cwd"])
                    assert cwd == Path(receipt["worktreePath"])
                    assert git(cwd, "rev-parse", "HEAD") == base
                    assert (cwd / "shared.txt").read_text(encoding="utf-8") == key.upper()
                assert receipts["alpha"]["cwd"] != receipts["bravo"]["cwd"]

                if registered:
                    listing = (await client.get(
                        f"/api/v1/fleet/dev/workspaces/{binding['devWorkspaceId']}/checkouts", headers=headers,
                    )).raise_for_status().json()
                    registered_checkouts = {row["id"]: row for row in listing["items"]}
                    assert len(registered_checkouts) == 2
                    for receipt in receipts.values():
                        row = registered_checkouts[receipt["checkoutId"]]
                        assert (row["state"], row["cwd"], row["baseSha"]) == ("ready", receipt["cwd"], base)
                first = receipts["alpha"]
                replay = await fleet_hub.call_node_rpc(workspace, node_id, {
                    "type": "orch.dispatch", "requestId": first["id"], "dispatchId": first["id"],
                    "runId": run["id"], "taskId": tasks["alpha"]["id"], "attempt": 1,
                    "taskKey": "alpha", "taskTitle": "alpha", "provider": "codex",
                    "isolation": "worktree", "baseSha": base, "cwd": str(repo), "prompt": "ALPHA",
                    **({"operationId": first["id"], "deliveryFence": first["deliveryFence"]} if outbox else {}),
                    **({**binding, "checkoutId": first["checkoutId"], "workspaceRepoKey": registered_repo_key}
                       if registered else {}),
                }, required_capability="orch.dispatch.v2" if outbox else "orch.worktree.v1")
                assert replay["ok"] and (replay["worktreeId"], replay["sessionId"]) == (first["id"], first["sessionId"])
                assert len(adapter.sessions) == len(adapter.writes) == 2
                assert (git(repo, "status", "--porcelain=v1"), git(repo, "write-tree")) == saved
                assert git(repo, "rev-parse", "HEAD") == base
                assert (repo / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"
                wrong_repo_rejected = False
                if registered:
                    before_invalid = git(repo, "worktree", "list", "--porcelain")
                    wrong_project = (await client.post("/api/v1/fleet/dev/projects", headers=headers, json={
                        "name": "Misbound project", "repoKey": "git:" + "0" * 64,
                    })).raise_for_status().json()
                    wrong_workspace = (await client.post("/api/v1/fleet/dev/workspaces", headers=headers, json={
                        "name": "Misbound workspace", "clientKey": "wrong-repo", "projectId": wrong_project["id"],
                        "desiredNodeId": node_id, "desiredBaseSha": base,
                    })).raise_for_status().json()
                    bad_run = (await client.post("/api/v1/fleet/orch/runs", headers=headers, json={
                        "title": "Wrong repo smoke", "defaultNodeId": node_id, "tasks": [{
                            "key": "bad", "title": "bad", "provider": "codex",
                            "devWorkspaceId": wrong_workspace["id"], "workspaceGeneration": wrong_workspace["generation"],
                            "payload": {"cwd": str(repo), "prompt": "MUST NOT WRITE"},
                        }],
                    })).raise_for_status().json()
                    for _ in range(100):
                        result = (await client.get(f"/api/v1/fleet/orch/runs/{bad_run['id']}",
                                                   headers=headers)).raise_for_status().json()
                        if result["run"]["status"] != "running":
                            break
                        await asyncio.sleep(0.08)
                    assert result["run"]["status"] == "failed", result
                    rejected, = result["tasks"][0]["dispatches"]
                    assert rejected["deliveryErrorCode"] == "workspace_repo_mismatch", result
                    assert len(adapter.sessions) == len(adapter.writes) == 2
                    assert git(repo, "worktree", "list", "--porcelain") == before_invalid
                    wrong_repo_rejected = True
                return {"runId": run["id"], "baseSha": base,
                        "worktrees": {k: {"dispatchId": v["id"], "file": k.upper()} for k, v in receipts.items()},
                        "replayed": first["id"], "original": "ORIGINAL", "worktreeCount": 2,
                        "transport": "real local HTTP and Fleet WebSocket", "adapter": "deterministic test fixture",
                        "delivery": "durable command outbox" if outbox else "legacy RPC",
                        "registeredCheckouts": len(registered_checkouts) if registered else 0,
                        "wrongRepoRejected": wrong_repo_rejected,
                        "database": "PostgreSQL (RLS, migrated)" if postgres_url else "disposable SQLite"}
        finally:
            if worker is not None:
                stop_worker.set()
                await worker
            if running is not None:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            server.should_exit = True
            await serving
            engine.dispose()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox", action="store_true", help="Verify the V2 durable command path")
    parser.add_argument("--registered", action="store_true", help="Run with a registered project/workspace and checkout receipts")
    parser.add_argument("--postgres", action="store_true",
                        help="Use fresh loopback database from STUDIOLO_WORKTREE_SMOKE_POSTGRES_URL")
    options = parser.parse_args()
    url = os.environ.get("STUDIOLO_WORKTREE_SMOKE_POSTGRES_URL") if options.postgres else None
    if options.postgres and not url:
        parser.error("--postgres requires STUDIOLO_WORKTREE_SMOKE_POSTGRES_URL")
    with TemporaryDirectory(prefix="studiolo-worktree-qa-") as directory:
        result = await asyncio.wait_for(validate(
            Path(directory), outbox=options.outbox or options.registered,
            registered=options.registered, postgres_url=url,
        ), 90)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
