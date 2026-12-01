"""Validate and persist node chat batches on Core."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import AgentNode, ChatCheckpoint, ChatMessage, ChatSession, ChatSessionTombstone, ChatToolCall, ChatTurn, utcnow
from ..tenancy import apply_workspace_scope, current_workspace, workspace_scope
from .schemas import MAX_SESSION_SEQ


MAX_BATCH_ROWS = 200
MAX_PREVIEW_BYTES = 8 * 1024
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SESSION_KEY = ("workspace_id", "node_id", "provider", "external_session_id")
CHILD_TABLES = (ChatTurn, ChatMessage, ChatToolCall, ChatCheckpoint)


def _from_millis(value: object) -> datetime:
    if type(value) is not int:
        raise ValueError("Expected a Unix timestamp in milliseconds")
    try:
        return UTC_EPOCH + timedelta(milliseconds=value)
    except OverflowError as exc:
        raise ValueError("Unix timestamp is out of range") from exc


def _truncate_preview(value: str | None) -> str | None:
    if value is None:
        return None
    encoded = value.encode("utf-8")
    marker = "…"
    if len(encoded) <= MAX_PREVIEW_BYTES:
        return value
    return encoded[:MAX_PREVIEW_BYTES - len(marker.encode("utf-8"))].decode("utf-8", errors="ignore") + marker


Sequence = Annotated[int, Field(ge=0, le=MAX_SESSION_SEQ)]
ExternalId = Annotated[str, Field(min_length=1, max_length=255)]
ShortId = Annotated[str, Field(min_length=1, max_length=64)]
Cwd = Annotated[str, Field(max_length=1024)]
EventStatus = Annotated[str, Field(min_length=1, max_length=20)]
Timestamp = Annotated[datetime, BeforeValidator(_from_millis, json_schema_input_type=int)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, alias_generator=to_camel)


class _SessionInput(_Input):
    external_session_id: ExternalId
    provider: Literal["hermes", "codex", "opencode", "antigravity", "openclaw", "dsh"]
    dispatch_id: Annotated[str, Field(max_length=36)] | None = None
    title: Annotated[str, Field(max_length=200)] | None = None
    cwd: Cwd | None = None
    head_epoch: ShortId | None = None
    head_node_seq: Sequence = 0
    last_turn_at: Timestamp | None = None


class _SequencedInput(_Input):
    node_seq: Sequence


class _TurnInput(_SequencedInput):
    turn_id: ShortId
    status: EventStatus
    source: Annotated[str, Field(min_length=1, max_length=20)]
    started_at: Timestamp
    ended_at: Timestamp | None = None
    usage_json: dict[str, JsonValue] | None = Field(default=None, alias="usage")


class _MessageInput(_SequencedInput):
    message_key: Annotated[str, Field(min_length=1, max_length=128)]
    turn_id: ShortId | None = None
    role: Annotated[str, Field(min_length=1, max_length=16)]
    text: str = ""
    thought: str = ""
    is_partial: bool = False
    attachments_json: list[JsonValue] | dict[str, JsonValue] | None = Field(default=None, alias="attachments")
    system_events_json: list[JsonValue] | dict[str, JsonValue] | None = Field(default=None, alias="systemEvents")


class _ToolCallInput(_SequencedInput):
    call_id: ShortId
    turn_id: ShortId
    name: Annotated[str, Field(min_length=1, max_length=128)]
    status: EventStatus
    input_json: JsonValue = Field(default=None, alias="input")
    output_preview: str | None = None
    duration_ms: Annotated[int, Field(ge=0, le=(1 << 31) - 1)] | None = None


class _CheckpointInput(_Input):
    checkpoint_id: ShortId
    turn_id: ShortId
    cwd: Cwd
    before_tree: ShortId | None = None
    after_tree: ShortId | None = None


class ChatBatchInput(_Input):
    session: _SessionInput
    turns: list[_TurnInput] = Field(default_factory=list)
    messages: list[_MessageInput] = Field(default_factory=list)
    tool_calls: list[_ToolCallInput] = Field(default_factory=list)
    checkpoints: list[_CheckpointInput] = Field(default_factory=list)
    deleted_session_ids: list[ExternalId] = Field(default_factory=list)

    @field_validator("turns", "messages", "tool_calls", "checkpoints", mode="before")
    @classmethod
    def _check_list_size(cls, value: object) -> object:
        if isinstance(value, list) and len(value) > MAX_BATCH_ROWS:
            raise HTTPException(413, f"Each chat record list may contain at most {MAX_BATCH_ROWS} entries")
        return value


class ChatBatchOut(BaseModel):
    sessionId: str | None
    ackedSeq: int
    accepted: int = 0
    duplicates: int = 0
    tombstoned: bool = False


def _lock_node(db: Session, node: AgentNode) -> None:
    # Serialize deletion and ingest even when neither the session nor its tombstone exists yet.
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    token_is_current = select(AgentNode.id).where(
        AgentNode.id == node.id, AgentNode.workspace_id == node.workspace_id,
        AgentNode.token_hash == node.token_hash, AgentNode.revoked_at.is_(None),
    ).with_for_update()
    if db.scalar(token_is_current) is None:
        raise HTTPException(401, "Invalid node credential")


def _delete_sessions(db: Session, insert, scope: dict, external_ids: list[str]) -> int:
    ids = list(dict.fromkeys(external_ids))
    accepted = 0
    for start in range(0, len(ids), MAX_BATCH_ROWS):
        chunk = ids[start:start + MAX_BATCH_ROWS]
        tombstones = insert(ChatSessionTombstone.__table__).values([
            dict(scope, external_session_id=external_id, deleted_by=scope["node_id"]) for external_id in chunk
        ])
        accepted += len(db.scalars(tombstones.on_conflict_do_nothing(index_elements=SESSION_KEY)
                                   .returning(ChatSessionTombstone.external_session_id)).all())
        sessions = delete(ChatSession).filter_by(**scope).where(ChatSession.external_session_id.in_(chunk))
        if db.get_bind().dialect.name == "sqlite":
            # The shared SQLite engine does not enable foreign key enforcement.
            removed = db.scalars(sessions.returning(ChatSession.id)).all()
            if removed:
                for model in CHILD_TABLES:
                    db.execute(delete(model).where(model.session_id.in_(removed)))
        else:
            db.execute(sessions)
    return accepted


def _upsert_session(
    db: Session, insert, scope: dict, header: _SessionInput, *, sqlite: bool,
) -> tuple[str, int, str, str | None]:
    table = ChatSession.__table__
    values = header.model_dump(exclude={"provider", "external_session_id", "dispatch_id"})
    values["head_epoch"] = header.head_epoch or ""
    if header.dispatch_id:
        values.update(kind="orch", origin_dispatch_id=header.dispatch_id)
    stmt = insert(table).values(id=str(uuid4()), **scope, **values)
    incoming = stmt.excluded
    current = table.c
    greatest = func.max if sqlite else func.greatest
    fresh = incoming.head_node_seq >= current.head_node_seq
    advance = incoming.head_node_seq > current.head_node_seq
    updates = {"head_node_seq": greatest(current.head_node_seq, incoming.head_node_seq)}
    if header.head_epoch is not None:
        updates["head_epoch"] = case(
            (or_(advance, fresh & (current.head_epoch == "")), incoming.head_epoch), else_=current.head_epoch,
        )
    for name in ("title", "cwd"):
        if name in header.model_fields_set:
            updates[name] = case((fresh, incoming[name]), else_=current[name])
    if header.last_turn_at is not None:
        updates["last_turn_at"] = greatest(func.coalesce(current.last_turn_at, incoming.last_turn_at), incoming.last_turn_at)
    if header.dispatch_id:
        updates.update(kind=incoming.kind, origin_dispatch_id=incoming.origin_dispatch_id)
    changed = or_(*(current[name].is_distinct_from(value) for name, value in updates.items()))
    head = (current.id, current.head_node_seq, current.head_epoch, current.kind, current.origin_dispatch_id)
    row = db.execute(stmt.on_conflict_do_update(
        index_elements=SESSION_KEY, set_=dict(updates, updated_at=utcnow()), where=changed,
    ).returning(*head)).one_or_none()
    if row is None:
        # A replay skips the UPDATE so it also keeps updated_at intact.
        row = db.execute(select(*head).filter_by(**scope)).one()
    return row.id, row.head_node_seq, row.head_epoch, row.origin_dispatch_id if row.kind == "orch" else None


def _upsert_children(db: Session, insert, model, keys: tuple[str, ...], scope: dict, items: list[BaseModel]) -> int:
    if not items:
        return 0
    table = model.__table__
    sequenced = model is not ChatCheckpoint
    rows = {}
    for item in items:
        values = item.model_dump()
        key = tuple(values[name] for name in keys)
        previous = rows.get(key)
        if sequenced and previous is not None and previous["node_seq"] >= values["node_seq"]:
            continue
        if model is ChatToolCall:
            values["output_preview"] = _truncate_preview(values["output_preview"])
        rows[key] = values
    stmt = insert(table).values([dict(scope, id=str(uuid4()), **values) for values in rows.values()])
    incoming = stmt.excluded
    if sequenced:
        updates = {column: incoming[column] for column in type(items[0]).model_fields if column not in keys}
        updates["node_epoch"] = incoming.node_epoch
        changed = incoming.node_seq > table.c.node_seq
    else:
        updates = {
            "turn_id": incoming.turn_id, "cwd": incoming.cwd,
            "before_tree": func.coalesce(incoming.before_tree, table.c.before_tree),
            "after_tree": func.coalesce(incoming.after_tree, table.c.after_tree),
        }
        changed = or_(*(table.c[name].is_distinct_from(value) for name, value in updates.items()))
    return len(db.scalars(stmt.on_conflict_do_update(
        index_elements=("workspace_id", "session_id", *keys), set_=updates, where=changed,
    ).returning(table.c.id)).all())


def ingest_batch(db: Session, node: AgentNode, payload: ChatBatchInput) -> ChatBatchOut:
    if current_workspace.get() != node.workspace_id:
        raise RuntimeError("ingest_batch requires workspace_scope for the node's workspace")

    with workspace_scope(node.workspace_id):
        groups = (
            (ChatTurn, ("turn_id",), payload.turns),
            (ChatMessage, ("message_key",), payload.messages),
            (ChatToolCall, ("turn_id", "call_id"), payload.tool_calls),
            (ChatCheckpoint, ("checkpoint_id",), payload.checkpoints),
        )
        _lock_node(db, node)
        sqlite = db.get_bind().dialect.name == "sqlite"
        if not sqlite:
            # Node authentication can start this transaction before the scope is known.
            apply_workspace_scope(db.connection())
        insert = sqlite_insert if sqlite else postgres_insert
        header = payload.session
        node_scope = {"workspace_id": node.workspace_id, "node_id": node.id, "provider": header.provider}
        session_scope = dict(node_scope, external_session_id=header.external_session_id)
        result = ChatBatchOut(sessionId=None, ackedSeq=header.head_node_seq, tombstoned=True)
        if db.get(ChatSessionTombstone, session_scope) is not None:
            return result

        result.accepted = _delete_sessions(db, insert, node_scope, payload.deleted_session_ids)
        result.duplicates = len(payload.deleted_session_ids) - result.accepted
        if header.external_session_id in payload.deleted_session_ids:
            return result

        result.sessionId, result.ackedSeq, stored_epoch, origin_dispatch_id = _upsert_session(
            db, insert, session_scope, header, sqlite=sqlite,
        )
        result.tombstoned = False
        child_scope = {"workspace_id": node.workspace_id, "session_id": result.sessionId}
        sequenced_scope = dict(child_scope, node_epoch=header.head_epoch or stored_epoch)
        for model, keys, items in groups:
            scope = child_scope if model is ChatCheckpoint else sequenced_scope
            accepted = _upsert_children(db, insert, model, keys, scope, items)
            result.accepted += accepted
            result.duplicates += len(items) - accepted
        if origin_dispatch_id and payload.turns:
            # Fill provenance for new and replayed turns without changing their sequence or ingest counts.
            db.execute(update(ChatTurn).filter_by(**child_scope).where(
                ChatTurn.turn_id.in_(turn.turn_id for turn in payload.turns),
                or_(ChatTurn.dispatch_id.is_(None), ChatTurn.dispatch_id == ""),
            ).values(dispatch_id=origin_dispatch_id))
        return result
