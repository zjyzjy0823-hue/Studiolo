"""Read-only workspace recovery; the registry and dispatch receipt own the identity.

Never infer a session from cwd, a title, latest traffic, or client-supplied Node IDs.
A socket response is a snapshot, not a control lease or proof a process is running.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session, aliased

from ..models import AgentNode, ChatMessage, ChatSession, ChatSessionTombstone
from ..orch.models import OrchDispatch, OrchDispatchCommand, OrchRun, OrchTask
from .models import Checkout, DevWorkspace, Project
from .schemas import Generation, _Input
from .service import RegistryError, get_workspace


MESSAGE_LIMIT = 40
TEXT_LIMIT = 4_000
MAX_SEQ = 2**53 - 1
Roles = Literal["user", "assistant", "system"]
ROLES = ("user", "assistant", "system")


class SessionReadInput(_Input):
    workspace_generation: Generation
    source: Literal["node", "archive"] = "node"


class SessionRef(BaseModel):
    dispatchId: str
    checkoutId: str
    workspaceGeneration: int
    nodeId: str
    provider: str
    sessionId: str
    taskTitle: str
    runId: str
    attempt: int
    dispatchStatus: str
    createdAt: datetime
    # None permits a fresh read request. No value grants control or proves a Socket is online.
    archiveOnlyReason: Literal["archived", "old_generation", "superseded", "checkout_unavailable",
                               "node_removed", "identity_conflict", "session_deleted"] | None = None


class SessionList(BaseModel):
    items: list[SessionRef]
    nextCursor: str | None


class SessionMessage(BaseModel):
    role: Roles
    text: str


class SessionReadOut(BaseModel):
    session: SessionRef
    source: Literal["node", "core", "none"]
    reason: str | None = None
    epoch: str | None = None
    lastSeq: int | None = None
    messages: list[SessionMessage]


@dataclass(frozen=True)
class Recovery:
    ref: SessionRef
    worktree_id: str | None
    repo_key: str

    def frame(self, workspace_id: str) -> dict:
        return {
            "type": "orch.session.read",
            "operationId": self.ref.dispatchId,
            "checkoutId": self.ref.checkoutId,
            "devWorkspaceId": workspace_id,
            "workspaceGeneration": self.ref.workspaceGeneration,
            "workspaceRepoKey": self.repo_key,
            "worktreeId": self.worktree_id,
            "provider": self.ref.provider,
            "sessionId": self.ref.sessionId,
        }


def _relations(tenant: str, workspace_id: str):
    d, c, t, o = OrchDispatch, Checkout, OrchTask, OrchDispatchCommand
    newer = aliased(OrchDispatch)
    duplicate = aliased(OrchDispatch)
    another = select(duplicate.id).where(
        duplicate.workspace_id == tenant, duplicate.id != d.id, duplicate.node_id == d.node_id,
        duplicate.provider == d.provider, duplicate.session_id == d.session_id,
    ).correlate(d).exists()
    archive_identity = (
        ChatSession.workspace_id == tenant, ChatSession.node_id == d.node_id,
        ChatSession.provider == d.provider, ChatSession.external_session_id == d.session_id,
    )
    wrong_origin = select(ChatSession.id).where(
        *archive_identity, (ChatSession.kind != "orch") | (ChatSession.origin_dispatch_id.is_distinct_from(d.id)),
    ).correlate(d).exists()
    removed = select(ChatSessionTombstone.deleted_at).where(
        ChatSessionTombstone.workspace_id == tenant, ChatSessionTombstone.node_id == d.node_id,
        ChatSessionTombstone.provider == d.provider, ChatSessionTombstone.external_session_id == d.session_id,
    ).correlate(d).exists()
    return (
        select(c, d, t.title, o.payload, Project.repo_key, AgentNode.id,
               select(newer.id).where(
                   newer.workspace_id == tenant, newer.task_id == d.task_id, newer.run_id == d.run_id,
                   newer.attempt > d.attempt,
               ).correlate(d).exists(), another | wrong_origin, removed, DevWorkspace.id,
               DevWorkspace.generation, DevWorkspace.archived_at, DevWorkspace.desired_node_id)
        .select_from(c)
        .join(d, and_(d.id == c.dispatch_id, d.workspace_id == c.workspace_id, d.node_id == c.node_id))
        .join(t, and_(t.id == d.task_id, t.run_id == d.run_id, t.workspace_id == d.workspace_id,
                      t.dev_workspace_id == c.dev_workspace_id, t.workspace_generation == c.workspace_generation))
        .join(OrchRun, and_(OrchRun.id == d.run_id, OrchRun.workspace_id == d.workspace_id))
        .join(o, and_(o.operation_id == d.id, o.workspace_id == d.workspace_id, o.node_id == d.node_id))
        .join(DevWorkspace, and_(DevWorkspace.id == c.dev_workspace_id, DevWorkspace.workspace_id == c.workspace_id))
        .join(Project, and_(Project.id == DevWorkspace.project_id, Project.workspace_id == DevWorkspace.workspace_id))
        .outerjoin(AgentNode, and_(AgentNode.id == d.node_id, AgentNode.workspace_id == d.workspace_id,
                                  AgentNode.revoked_at.is_(None)))
        .where(c.workspace_id == tenant, c.dev_workspace_id == workspace_id,
               d.session_id.is_not(None), func.length(func.trim(d.session_id)) > 0)
    )


def _verified(row) -> Recovery | None:
    c, d, title, payload, repo, node_id, superseded, conflicting, deleted, workspace_id, generation, archived_at, desired_node = row
    if not isinstance(payload, dict) or not all((
        payload.get("dispatchId") == d.id,
        payload.get("checkoutId") == c.id,
        payload.get("workspaceRepoKey") == repo,
        payload.get("devWorkspaceId") == workspace_id,
        type(payload.get("workspaceGeneration")) is int and payload["workspaceGeneration"] == c.workspace_generation,
        payload.get("provider") == d.provider,
    )):
        return None
    reason = None
    if deleted:
        reason = "session_deleted"
    elif conflicting:
        reason = "identity_conflict"
    elif archived_at is not None:
        reason = "archived"
    elif c.workspace_generation != generation:
        reason = "old_generation"
    elif superseded:
        reason = "superseded"
    elif node_id is None:
        reason = "node_removed"
    elif (c.state != "ready" or c.node_id != desired_node or not c.worktree_id
          or (c.worktree_id, c.worktree_path, c.cwd, c.base_sha) != (d.worktree_id, d.worktree_path, d.cwd, d.base_sha)):
        reason = "checkout_unavailable"
    return Recovery(SessionRef(
        dispatchId=d.id, checkoutId=c.id, workspaceGeneration=c.workspace_generation,
        nodeId=d.node_id, provider=d.provider, sessionId=d.session_id, taskTitle=title,
        runId=d.run_id, attempt=d.attempt, dispatchStatus=d.status,
        createdAt=d.created_at, archiveOnlyReason=reason,
    ), c.worktree_id, repo)


def list_sessions(db: Session, tenant: str, workspace_id: str, cursor: str | None, limit: int) -> SessionList:
    get_workspace(db, tenant, workspace_id)
    stmt = _relations(tenant, workspace_id)
    if cursor is not None:
        previous = db.execute(stmt.where(OrchDispatch.id == cursor)).one_or_none()
        if previous is None:
            raise RegistryError(400, "invalid_cursor")
        created_at = previous[1].created_at
        stmt = stmt.where((OrchDispatch.created_at < created_at) |
                          and_(OrchDispatch.created_at == created_at, OrchDispatch.id < cursor))
    rows = db.execute(stmt.order_by(OrchDispatch.created_at.desc(), OrchDispatch.id.desc()).limit(limit + 1)).all()
    items = [entry.ref for row in rows[:limit] if (entry := _verified(row)) is not None]
    return SessionList(items=items, nextCursor=rows[limit - 1][1].id if len(rows) > limit else None)


def get_session(db: Session, tenant: str, workspace_id: str, dispatch_id: str) -> Recovery:
    get_workspace(db, tenant, workspace_id)
    row = db.execute(_relations(tenant, workspace_id).where(OrchDispatch.id == dispatch_id)).one_or_none()
    found = _verified(row) if row is not None else None
    if found is None:
        raise RegistryError(404, "workspace_session_not_found")
    return found


def archive(db: Session, tenant: str, recovered: Recovery, reason: str | None = None) -> SessionReadOut:
    ref = recovered.ref
    if ref.archiveOnlyReason in ("identity_conflict", "session_deleted"):
        return SessionReadOut(session=ref, source="none", reason=ref.archiveOnlyReason, messages=[])
    text = func.substr(ChatMessage.text, 1, TEXT_LIMIT)
    rows = db.execute(select(ChatMessage.role, text).join(ChatSession, ChatSession.id == ChatMessage.session_id)
                      .where(ChatSession.workspace_id == tenant, ChatMessage.workspace_id == tenant,
                             ChatSession.node_id == ref.nodeId, ChatSession.provider == ref.provider,
                             ChatSession.external_session_id == ref.sessionId, ChatSession.kind == "orch",
                             ChatSession.origin_dispatch_id == ref.dispatchId, ChatMessage.role.in_(ROLES),
                             ChatMessage.text != "")
                      .order_by(ChatMessage.created_at.desc(), ChatMessage.node_seq.desc(), ChatMessage.id.desc())
                      .limit(MESSAGE_LIMIT)).all()
    return SessionReadOut(session=ref, source="core" if rows else "none",
                          reason=ref.archiveOnlyReason or reason or (None if rows else "no_archive"),
                          messages=[SessionMessage(role=role, text=value) for role, value in reversed(rows)])


def node_snapshot(ref: SessionRef, frame: dict, reply: dict) -> SessionReadOut | None:
    # Old Nodes ignore an unknown RPC or return unsupported. No generic chat fallback.
    if reply.get("ok") is not True or reply.get("binding") != {
        key: value for key, value in frame.items() if key != "type"
    }:
        return None
    epoch, seq, messages = reply.get("epoch"), reply.get("lastSeq"), reply.get("messages")
    if (not isinstance(epoch, str) or not 1 <= len(epoch) <= 64
            or type(seq) is not int or not 0 < seq <= MAX_SEQ or not isinstance(messages, list)):
        return None
    return SessionReadOut(
        session=ref, source="node", epoch=epoch, lastSeq=seq,
        messages=[SessionMessage(role=item["role"], text=item["text"][:TEXT_LIMIT])
                  for item in messages[-MESSAGE_LIMIT:]
                  if isinstance(item, dict) and item.get("role") in ROLES
                  and isinstance(item.get("text"), str) and item["text"]],
    )
