"""Transaction-local workspace context for PostgreSQL row-level security."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, SessionTransaction


current_workspace: ContextVar[str | None] = ContextVar("current_workspace", default=None)


@contextmanager
def workspace_scope(workspace_id: str) -> Iterator[None]:
    token = current_workspace.set(str(workspace_id))
    try:
        yield
    finally:
        current_workspace.reset(token)


def apply_workspace_scope(connection: Connection) -> None:
    workspace_id = current_workspace.get()
    if workspace_id is None or connection.dialect.name != "postgresql":
        return
    connection.exec_driver_sql("SELECT set_config('app.workspace_id', %s, true)", (workspace_id,))


@event.listens_for(Session, "after_begin")
def _apply_workspace_after_begin(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    apply_workspace_scope(connection)
