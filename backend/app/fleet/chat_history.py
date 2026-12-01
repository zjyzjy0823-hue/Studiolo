"""Read the Core archive for an authenticated Fleet node."""

from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AgentNode, ChatMessage, ChatSession, ChatToolCall
from ..tenancy import apply_workspace_scope, workspace_scope
from ..utils.time import iso_utc
from .schemas import MAX_SESSION_SEQ


DEFAULT_HISTORY_LIMIT = 50
MAX_HISTORY_LIMIT = 200
_CURSOR = re.compile(r"c1:([0-9]{1,19})")


@contextmanager
def _archive_scope(db: Session, workspace_id: str) -> Iterator[None]:
    with workspace_scope(workspace_id), db.no_autoflush:
        # REST authentication and the WS node lookup can start the transaction first.
        if db.in_transaction():
            apply_workspace_scope(db.connection())
        yield


def _node_sessions(node: AgentNode):
    return select(ChatSession).where(
        ChatSession.workspace_id == node.workspace_id,
        ChatSession.node_id == node.id,
    ).order_by(ChatSession.last_turn_at.desc().nulls_last(), ChatSession.id)


def list_sessions(db: Session, node: AgentNode, *, include_orch: bool = False) -> list[dict]:
    with _archive_scope(db, node.workspace_id):
        query = _node_sessions(node)
        if not include_orch:
            query = query.where(ChatSession.kind == "chat")
        return [
            {
                "provider": session.provider,
                "sessionId": session.external_session_id,
                "title": session.title or session.external_session_id,
                "cwd": session.cwd or "",
                "updatedAt": iso_utc(session.last_turn_at or session.updated_at),
                "running": False,
                "pending": 0,
            }
            for session in db.scalars(query)
        ]


def find_session(db: Session, node: AgentNode, session_id: str, provider: str | None) -> ChatSession | None:
    with _archive_scope(db, node.workspace_id):
        query = _node_sessions(node).where(ChatSession.external_session_id == session_id)
        if provider is not None:
            query = query.where(ChatSession.provider == provider)
        return db.scalar(query.limit(1))


def page_history(
    db: Session, session: ChatSession | None, *, limit: int | None = None, before_cursor: str | None = None,
) -> dict:
    page = {"messages": [], "hasMoreBefore": False, "beforeCursor": None, "historySource": "core"}
    before_seq = None
    if before_cursor is not None:
        match = _CURSOR.fullmatch(before_cursor)
        if match is None or (before_seq := int(match[1])) > MAX_SESSION_SEQ:
            return {**page, "cursorExpired": True}
    if session is None:
        return page

    limit = DEFAULT_HISTORY_LIMIT if limit is None else max(1, min(limit, MAX_HISTORY_LIMIT))
    with _archive_scope(db, session.workspace_id):
        query = select(ChatMessage).where(
            ChatMessage.workspace_id == session.workspace_id,
            ChatMessage.session_id == session.id,
        )
        window = query if before_seq is None else query.where(ChatMessage.node_seq < before_seq)
        rows = db.scalars(window.order_by(ChatMessage.node_seq.desc(), ChatMessage.id.desc()).limit(limit)).all()
        if not rows:
            return page

        lowest_seq = rows[-1].node_seq
        has_more = db.scalar(select(query.where(ChatMessage.node_seq < lowest_seq).exists()))
        tools_by_turn = defaultdict(list)
        turn_ids = {row.turn_id for row in rows if row.turn_id is not None}
        if turn_ids:
            tools = db.scalars(select(ChatToolCall).where(
                ChatToolCall.workspace_id == session.workspace_id,
                ChatToolCall.session_id == session.id,
                ChatToolCall.turn_id.in_(turn_ids),
            ).order_by(ChatToolCall.node_seq, ChatToolCall.id))
            for tool in tools:
                tools_by_turn[tool.turn_id].append({
                    "callId": tool.call_id,
                    "name": tool.name,
                    "status": tool.status,
                    "input": tool.input_json,
                    "outputPreview": tool.output_preview,
                    "durationMs": tool.duration_ms,
                })

        return {
            "messages": [
                {
                    "id": row.message_key,
                    "role": row.role,
                    "text": row.text,
                    "thought": row.thought,
                    "toolCalls": tools_by_turn.get(row.turn_id, []),
                    "attachments": row.attachments_json if row.attachments_json is not None else [],
                    "turnId": row.turn_id,
                    "nodeSeq": row.node_seq,
                }
                for row in reversed(rows)
            ],
            "hasMoreBefore": has_more,
            "beforeCursor": f"c1:{lowest_seq}" if has_more else None,
            "historySource": "core",
        }


def build_snapshot(db: Session, session: ChatSession | None, *, limit: int = DEFAULT_HISTORY_LIMIT) -> dict:
    return {**page_history(db, session, limit=limit), "running": False, "runId": None, "todos": None}
