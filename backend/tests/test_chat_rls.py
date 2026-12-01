"""Run the RLS case via STUDIOLO_CHAT_RLS_TEST_DATABASE with a non-bypass PostgreSQL owner."""

import os
from dataclasses import replace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app import runtime_mode
from app.database import get_db
from app.fleet.chat_ingest import ChatBatchInput, ingest_batch
from app.main import app
from app.models import AgentNode, ChatSession, ChatSessionTombstone
from app.tenancy import current_workspace, workspace_scope
from helpers import BACKEND_ROOT
from test_chat_ingest import INGEST, TABLES, _register_node, batch, database, node  # noqa: F401


def test_scoped_ingest_persists_chat_rows(node, database, batch):
    info, _ = node
    with database() as db:
        agent = db.get(AgentNode, info["id"])
        with workspace_scope(info["workspaceId"]):
            result = ingest_batch(db, agent, ChatBatchInput.model_validate(batch))
        assert current_workspace.get() is None
        db.commit()

    assert (result.ackedSeq, result.accepted, result.duplicates, result.tombstoned) == (1234, 4, 0, False)
    with database() as db:
        for model in TABLES:
            assert db.scalars(select(model.workspace_id)).one() == info["workspaceId"]
        assert db.scalars(select(ChatSession.id)).one() == result.sessionId


@pytest.fixture
def postgres_sessions(monkeypatch):
    url = os.environ.get("STUDIOLO_CHAT_RLS_TEST_DATABASE", "sqlite://")
    url = make_url(url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("RLS 只在 PostgreSQL 生效")

    schema = f"chat_rls_{uuid4().hex}"
    url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(url, pool_size=1, max_overflow=0)
    try:
        with engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        config = Config(str(BACKEND_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
        with monkeypatch.context() as patch:
            patch.setattr("app.database.DATABASE_URL", url.render_as_string(hide_password=False))
            command.upgrade(config, "head")
        yield sessionmaker(engine, autoflush=False, expire_on_commit=False)
    finally:
        try:
            with engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            engine.dispose()


@pytest.fixture
def postgres_client(postgres_sessions, client, monkeypatch):
    def postgres_db():
        with postgres_sessions() as db:
            yield db

    with monkeypatch.context() as patch:
        patch.setitem(app.dependency_overrides, get_db, postgres_db)
        patch.setattr(runtime_mode, "runtime_config", replace(runtime_mode.runtime_config, mode="core"))
        yield client


def test_postgres_scope_isolates_chat_rows(postgres_client, postgres_sessions, batch):
    workspace_ids = []
    for username in ("rls_owner_a", "rls_owner_b"):
        registration = postgres_client.post(
            "/api/v1/auth/register", json={"username": username, "password": "password123"},
        )
        assert registration.status_code == 201, registration.text
        owner = {"Authorization": f"Bearer {registration.json()['access_token']}"}
        info, headers = _register_node(postgres_client, owner)
        workspace_ids.append(info["workspaceId"])
        response = postgres_client.post(INGEST, headers=headers, json={**batch, "deletedSessionIds": ["deleted"]})
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 5

    models = (*TABLES, ChatSessionTombstone)
    for workspace_id in workspace_ids:
        with workspace_scope(workspace_id), postgres_sessions() as db:
            for model in models:
                assert db.scalars(select(model.workspace_id)).all() == [workspace_id]
        # Reuse the same pooled connection in a transaction without a scope.
        with postgres_sessions() as db:
            for model in models:
                assert db.scalars(select(model.workspace_id)).all() == []

    first, second = workspace_ids
    with workspace_scope(first), postgres_sessions() as db:
        with pytest.raises(DBAPIError) as error:
            db.execute(update(ChatSession).values(workspace_id=second))
        assert error.value.orig.sqlstate == "42501"  # WITH CHECK rejected the new workspace.
