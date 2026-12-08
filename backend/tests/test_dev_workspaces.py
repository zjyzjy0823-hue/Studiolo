"""Core HTTP entry points, transactional checkout authority, and migration compatibility."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import subprocess
import sys
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, func, inspect, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app import runtime_mode
from app.dev_workspaces import service
from app.dev_workspaces.models import Checkout, DevWorkspace, Project
from app.dev_workspaces.schemas import CheckoutObservation
from app.models import utcnow
from app.tenancy import workspace_scope
from app.utils.time import aware_utc
from helpers import BACKEND_ROOT
from test_chat_ingest import _register_node, database  # noqa: F401
from test_chat_rls import postgres_client, postgres_sessions  # noqa: F401
from test_orch import register


BASE = "/api/v1/fleet/dev"
PROJECTS = f"{BASE}/projects"
WORKSPACES = f"{BASE}/workspaces"
COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40


@pytest.fixture
def core(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core"))
    return client


def post(api, path, owner, data, expected=201):
    reply = api.post(path, headers=owner, json=data)
    assert reply.status_code == expected, reply.text
    return reply.json()


def bootstrap(api, user, *, label="a", pin=COMMIT, project_exists=False):
    node, _ = _register_node(api, user)
    project_spec = {"repoKey": "git:example/repo", "name": "Example", "defaultBaseRef": "refs/heads/main"}
    project = post(api, PROJECTS, user, project_spec, expected=200 if project_exists else 201)
    spec = {"clientKey": f"workspace:{label}", "name": f"Workspace {label}", "projectId": project["id"],
            "desiredNodeId": node["id"], "desiredBaseSha": pin}
    return node, project, project_spec, spec, post(api, WORKSPACES, user, spec)


def bind(db, ws, dispatch_id=None, **changes):
    return service.bind_checkout(db, ws["workspaceId"], ws["id"], **{
        "workspace_generation": ws["generation"], "node_id": ws["desiredNodeId"],
        "dispatch_id": dispatch_id or str(uuid4()), **changes,
    })


def evidence(ws, *, seq=1, path="/repo/checkouts/one", **changes):
    return CheckoutObservation.model_validate({
        "workspaceGeneration": ws["generation"], "observationSeq": seq, "state": "ready",
        "worktreeId": "unique-worktree", "worktreePath": path, "cwd": path, "baseSha": COMMIT, **changes,
    })


def report(db, ws, checkout, item, *, node_id=None):
    return service.record_checkout(
        db, ws["workspaceId"], checkout.id, node_id=node_id or ws["desiredNodeId"], observation=item,
    )


def conflict(code):
    return pytest.raises(service.RegistryError, match=f"^{code}$")


def test_core_registry_with_session_auth_and_retry(core, users):
    owner, other = users
    node, project, project_spec, spec, ws = bootstrap(core, owner, pin=None)
    assert project["id"] != ws["id"] != node["workspaceId"]
    assert ws["desiredBaseRef"] == "refs/heads/main" and ws["desiredBaseSha"] is None
    assert ws["generation"] == 1 and ws["status"] == "active"
    assert core.get(PROJECTS).status_code == 401
    assert post(core, PROJECTS, owner, project_spec, expected=200) == project
    assert post(core, PROJECTS, owner, {**project_spec, "name": "Collision"}, expected=409)["detail"] == "project_definition_conflict"
    assert post(core, WORKSPACES, owner, spec, expected=200) == ws
    assert post(core, WORKSPACES, owner, {**spec, "name": "Collision"}, expected=409)["detail"] == "workspace_create_conflict"
    for foreign_path in (f"{PROJECTS}/{project['id']}", f"{WORKSPACES}/{ws['id']}",
                         f"{WORKSPACES}/{ws['id']}/checkouts"):
        assert core.get(foreign_path, headers=other).status_code == 404
    other_node, _ = _register_node(core, other)
    assert post(core, WORKSPACES, other, {**spec, "desiredNodeId": other_node["id"]}, expected=404)["detail"] == "project_not_found"
    assert post(core, WORKSPACES, owner, {**spec, "clientKey": "other", "desiredNodeId": other_node["id"]},
                expected=404)["detail"] == "node_not_found"
    other_project = post(core, PROJECTS, other, project_spec)
    assert other_project["id"] != project["id"] and other_project["workspaceId"] == other_node["workspaceId"]
    assert core.get(WORKSPACES, headers=other).json()["items"] == []
    assert post(core, f"{WORKSPACES}/{ws['id']}/archive", other, {"expectedGeneration": 1}, expected=404)["detail"] == "workspace_not_found"


def test_user_only_core_endpoint(client, monkeypatch):
    monkeypatch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="local"))
    assert client.get(PROJECTS).status_code == 404
    assert client.post(WORKSPACES, json={}).status_code == 404


def test_policy_and_shape_are_strict(core, users):
    owner, other = users
    node, _ = _register_node(core, owner)
    fresh, token = _register_node(core, owner)
    foreign, _ = _register_node(core, other)
    project_spec = {"name": "Restricted", "repoKey": "Restricted"}
    project = post(core, PROJECTS, owner, {**project_spec, "allowedNodeIds": [node["id"]]})
    assert core.get(PROJECTS, headers=token).status_code == 401
    assert post(core, PROJECTS, owner, {**project_spec, "repoKey": "Foreign", "allowedNodeIds": [foreign["id"]]},
                expected=404)["detail"] == "node_not_found"
    spec = {"name": "Target", "clientKey": "one", "projectId": project["id"], "desiredNodeId": node["id"]}
    assert post(core, WORKSPACES, owner, spec, expected=422)["detail"] == "base_required"
    assert post(core, WORKSPACES, owner, {**spec, "desiredNodeId": fresh["id"], "desiredBaseRef": "HEAD"},
                expected=409)["detail"] == "node_not_allowed_for_project"
    for fields in ({"worktreePath": "/out"}, {"pathPolicy": "shared"}, {"generation": 2},
                   {"desiredBaseRef": "refs/../bad"}, {"desiredBaseRef": "refs/heads/main.lock"},
                   {"desiredBaseSha": "f" * 41}):
        post(core, WORKSPACES, owner, spec | {"desiredBaseRef": "HEAD"} | fields, expected=422)


def test_ready_requires_lexical_path_evidence():
    ws = {"generation": 1}
    for bad in ({"cwd": "/elsewhere"}, {"cwd": "/repo/checkouts/one/../../outside"},
                {"worktreePath": "relative"}, {"worktreePath": "/"}, {"baseSha": "a" * 39},
                {"worktreeId": None}, {"observationSeq": "1"}, {"dirty": "false"}):
        with pytest.raises(ValidationError):
            evidence(ws, **bad)
    win = evidence(ws, path="C:/dev/checkouts/one", cwd=r"c:\Dev\Checkouts\One\sub", baseSha=COMMIT.upper())
    assert win.base_sha == COMMIT
    with pytest.raises(ValidationError):
        CheckoutObservation(workspace_generation=1, observation_seq=1, state="missing", cwd="/unknown")


def test_binding_requires_scope_and_preserves_rollback(core, users, database):
    owner, _ = users
    _, _, _, _, ws = bootstrap(core, owner)
    dispatch_id = str(uuid4())
    tenant = ws["workspaceId"]
    with database() as db:
        with conflict("workspace_not_found"):
            bind(db, ws, dispatch_id)
    with database() as db, workspace_scope(tenant):
        with conflict("base_mismatch"):
            bind(db, ws, dispatch_id, requested_base_sha=OTHER_COMMIT)
        first = bind(db, ws, dispatch_id)
        assert first.state == "reserved"
        assert first.cwd is None and first.base_sha is None and first.desired_base_sha == COMMIT
        assert bind(db, ws, dispatch_id).id == first.id
        db.rollback()
    with database() as db, workspace_scope(tenant):
        assert db.scalar(select(func.count()).select_from(Checkout)) == 0
        first = bind(db, ws, dispatch_id)
        second = bind(db, ws)
        assert first.id != second.id
        db.commit()
    with database() as db, workspace_scope(tenant):
        assert bind(db, ws, dispatch_id).id == first.id
    assert len(core.get(f"{WORKSPACES}/{ws['id']}/checkouts?limit=1", headers=owner).json()["items"]) == 1


def test_waives_no_physical_identity_and_ignores_stale_observations(core, users, database):
    owner, _ = users
    _, _, _, spec, ws = bootstrap(core, owner)
    _, _, _, _, peer_ws = bootstrap(core, owner, label="peer", project_exists=True)
    same_host_ws = post(core, WORKSPACES, owner, {**spec, "clientKey": "same-host"})
    tenant = ws["workspaceId"]
    with workspace_scope(tenant), database() as db:
        first, second = bind(db, ws), bind(db, ws)
        wrong_host = str(uuid4())
        first_ready = evidence(ws, path=r"C:\DEV\ONE", cwd=r"C:\DEV\ONE\sub", headSha=OTHER_COMMIT, dirty=True)
        with conflict("checkout_not_found"):
            report(db, ws, first, first_ready, node_id=wrong_host)
        with conflict("base_mismatch"):
            report(db, ws, first, evidence(ws, baseSha=OTHER_COMMIT))
        result, changed = report(db, ws, first, first_ready)
        assert changed and result.dirty is True and result.head_sha == OTHER_COMMIT and result.observed_at
        observed_at = result.observed_at
        assert report(db, ws, first, first_ready) == (result, False)
        assert aware_utc(result.observed_at) == aware_utc(observed_at)
        with conflict("observation_conflict"):
            report(db, ws, first, evidence(ws, dirty=False))
        with conflict("physical_checkout_already_bound"):
            report(db, ws, second, evidence(ws, worktreeId="another", path="c:/dev/one"))
        with conflict("physical_checkout_already_bound"):
            report(db, ws, second, evidence(ws, path="C:/dev/two"))
        other_checkout = bind(db, same_host_ws)
        with conflict("physical_checkout_already_bound"):
            report(db, same_host_ws, other_checkout, evidence(same_host_ws, worktreeId="another", path="C:/dev/one"))
        other_node_checkout = bind(db, peer_ws)
        # A path on a different registered host is a different physical resource.
        report(db, peer_ws, other_node_checkout, evidence(peer_ws, path="C:/dev/one"))
        lost = CheckoutObservation(workspace_generation=1, observation_seq=2, state="missing")
        assert report(db, ws, first, lost)[1]
        assert result.state == "missing" and result.worktree_path == r"C:\DEV\ONE" and result.dirty is True
        with conflict("stale_observation"):
            report(db, ws, first, first_ready)
        with conflict("checkout_identity_conflict"):
            report(db, ws, first, evidence(ws, seq=3, path="C:/dev/different"))
        _, recovered = report(db, ws, first, evidence(ws, seq=3, path="c:/dev/one", dirty=False))
        assert recovered and result.state == "ready" and result.dirty is False and result.observation_seq == 3
        db.commit()


def test_archive_is_nondestructive_and_renew_fences_old_node_evidence(core, users, database):
    owner, _ = users
    _, _, _, spec, ws = bootstrap(core, owner)
    tenant, url = ws["workspaceId"], f"{WORKSPACES}/{ws['id']}"
    another, _ = _register_node(core, owner)
    dispatch_id = str(uuid4())
    with workspace_scope(tenant), database() as db:
        first = bind(db, ws, dispatch_id)
        report(db, ws, first, evidence(ws, dirty=True))
        db.commit()
    archived = post(core, f"{url}/archive", owner, {"expectedGeneration": 1}, expected=200)
    assert archived == post(core, f"{url}/archive", owner, {"expectedGeneration": 1}, expected=200)
    assert archived["status"] == "archived" and archived["archivedAt"]
    assert core.get(WORKSPACES, headers=owner).json()["items"] == []
    assert core.get(f"{WORKSPACES}?includeArchived=true", headers=owner).json()["items"] == [archived]
    historical = core.get(f"{url}/checkouts", headers=owner).json()["items"][0]
    assert historical["worktreePath"] == "/repo/checkouts/one" and historical["state"] == "ready"
    assert historical["dirty"] is True and not historical["isCurrent"]
    with workspace_scope(tenant), database() as db:
        with conflict("workspace_archived"):
            bind(db, ws, dispatch_id)
        with conflict("workspace_archived"):
            report(db, ws, first, evidence(ws, seq=2))
    renew = {"expectedGeneration": 1, "desiredNodeId": another["id"], "desiredBaseSha": OTHER_COMMIT}
    fresh = post(core, f"{url}/renew", owner, renew, expected=200)
    assert fresh["status"] == "active" and fresh["generation"] == 2 and fresh["desiredBaseSha"] == OTHER_COMMIT
    assert fresh == post(core, f"{url}/renew", owner, renew, expected=200)
    assert fresh == post(core, WORKSPACES, owner, spec, expected=200)
    assert post(core, f"{url}/archive", owner, {"expectedGeneration": 1}, expected=409)["detail"] == "stale_generation"
    assert post(core, f"{url}/renew", owner, {**renew, "desiredBaseSha": COMMIT},
                expected=409)["detail"] == "stale_generation"
    with workspace_scope(tenant), database() as db:
        with conflict("stale_generation"):
            report(db, ws, first, evidence(ws, seq=5))
        with conflict("dispatch_checkout_conflict"):
            bind(db, fresh, dispatch_id)
        second = bind(db, fresh)
        assert first.id != second.id and second.state == "reserved" and second.base_sha is None
        db.commit()
    rows = {row["id"]: row for row in core.get(f"{url}/checkouts", headers=owner).json()["items"]}
    assert rows[first.id] == historical and rows[second.id]["isCurrent"]


def test_sqlite_migration_round_trip_keeps_unverified_legacy_orch_rows(tmp_path):
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    env = {**os.environ, "DATABASE_URL": url, "STUDIOLO_MODE": "local"}

    def migrate(action, revision):
        done = subprocess.run([sys.executable, "-m", "alembic", action, revision], env=env, cwd=BACKEND_ROOT,
                              capture_output=True, timeout=30)
        assert done.returncode == 0, done.stderr.decode()

    previous = "0028_orch_worktree_receipts"
    migrate("upgrade", previous)
    engine = create_engine(url)
    now, workspace = utcnow(), str(uuid4())
    with engine.begin() as db:
        db.execute(text("INSERT INTO users(id,username,email,password_hash,created_at,updated_at) "
                        "VALUES(1,'legacy','legacy@example.test','NOT_A_CREDENTIAL',:now,:now)"), {"now": now})
        db.execute(text("INSERT INTO workspaces(id,owner_user_id,name,kind,created_at,updated_at) "
                        "VALUES(:id,1,'Personal','personal',:now,:now)"), {"id": workspace, "now": now})
        db.execute(text("INSERT INTO orch_runs(id,workspace_id,initiator_user_id,title,status,created_at,updated_at) "
                        "VALUES(:id,:ws,1,'Existing run','succeeded',:now,:now)"),
                   {"id": str(uuid4()), "ws": workspace, "now": now})
        db.execute(text("INSERT INTO orch_tasks(id,workspace_id,run_id,task_key,title,depends_on_json,status,created_at,updated_at) "
                        "SELECT :id,:ws,id,'test','Historical test','[]','succeeded',:now,:now FROM orch_runs"),
                   {"id": str(uuid4()), "ws": workspace, "now": now})
        db.execute(text("INSERT INTO orch_dispatches(id,workspace_id,run_id,task_id,attempt,node_id,provider,status,created_at,updated_at) "
                        "SELECT :id,:ws,run_id,id,1,:node,'codex','succeeded',:now,:now FROM orch_tasks"),
                   {"id": str(uuid4()), "ws": workspace, "now": now, "node": str(uuid4())})
    for target in ("0029_dev_workspace_registry", previous, "head"):
        migrate("downgrade" if target == previous else "upgrade", target)
        with engine.connect() as db:
            assert db.execute(text("SELECT status,cwd,worktree_id,base_sha FROM orch_dispatches")).one() == (
                "succeeded", None, None, None,
            )
            if target == previous:
                assert not inspect(db).has_table("dev_checkouts")
            else:
                assert db.scalar(text("SELECT COUNT(*) FROM dev_checkouts")) == 0
    engine.dispose()


def test_postgres_registry_rls_and_concurrent_idempotent_binding(postgres_client, postgres_sessions):
    api = postgres_client
    user_a, user_b = [register(api, name) for name in ("reg_a", "reg_b")]
    _, _, _, _, first_ws = bootstrap(api, user_a)
    _, _, _, _, second_ws = bootstrap(api, user_b)
    ids = [first_ws["workspaceId"], second_ws["workspaceId"]]
    # Existing RLS fixture uses a size-one pool to test scope reuse. Use competing actual connections here.
    engine = create_engine(postgres_sessions.kw["bind"].url, pool_size=2, max_overflow=0)
    barrier, dispatch = Barrier(2), str(uuid4())

    def same_dispatch():
        with workspace_scope(ids[0]), sessionmaker(engine).begin() as db:
            barrier.wait(timeout=5)
            return bind(db, first_ws, dispatch).id

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(same_dispatch) for _ in range(2)]
            assert len({task.result(timeout=10) for task in futures}) == 1
    finally:
        engine.dispose()

    with postgres_sessions() as db:
        assert db.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")).one() == (False, False)
        for model in (Project, DevWorkspace, Checkout):
            assert db.scalars(select(model.workspace_id)).all() == []
    for tenant in ids:
        with workspace_scope(tenant), postgres_sessions() as db:
            for model in (Project, DevWorkspace):
                assert db.scalars(select(model.workspace_id)).all() == [tenant]
            assert db.scalars(select(Checkout.workspace_id)).all() == ([tenant] if tenant == ids[0] else [])
    with workspace_scope(ids[0]), postgres_sessions() as db:
        # Even bypassing the repository's WHERE filter cannot cross-reference a different tenant project.
        with pytest.raises(DBAPIError) as error:
            db.execute(update(DevWorkspace).values(project_id=second_ws["projectId"]))
        assert error.value.orig.sqlstate == "23503"
    with workspace_scope(ids[0]), postgres_sessions() as db:
        with pytest.raises(DBAPIError) as error:
            db.execute(update(Project).values(workspace_id=ids[1]))
        assert error.value.orig.sqlstate == "42501"
