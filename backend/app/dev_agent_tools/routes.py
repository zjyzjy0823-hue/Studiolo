"""Independent Core credentials; the normal user JWT can manage grants, never operate as an agent."""
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
import json
import secrets
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..database import get_db
from ..dev_inbox import service as inbox
from ..dev_inbox.schemas import AddEvent, EventsOut, TicketDetail, TicketSummary
from ..dev_workspaces.routes import _tenant
from ..dev_workspaces.service import RegistryError, get_workspace
from ..models import Agent, User, utcnow
from ..security import bearer, current_user
from ..tenancy import apply_workspace_scope, workspace_scope
from ..utils.time import aware_utc
from .contract import IssueGrant, TICKET_EVENTS, TOOLS
from .models import Call, Grant


def enabled(response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not runtime_mode.runtime_config.dev_agent_tools_enabled:
        raise HTTPException(404, "dev_agent_tools_disabled")


router = APIRouter(prefix="/api/v1/agent/dev-tools", tags=["development-agent-tools"],
                   dependencies=[Depends(runtime_mode.require_core_mode), Depends(enabled)])


def grant_info(g):
    return {"id": g.id, "agentId": g.agent_id, "scopes": g.scopes, "devWorkspaceIds": g.dev_workspace_ids,
            "createdAt": aware_utc(g.created_at), "expiresAt": aware_utc(g.expires_at), "revokedAt": aware_utc(g.revoked_at)}


@router.post("/grants", status_code=201)
def issue_grant(data: IssueGrant, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        a = db.scalar(select(Agent).where(Agent.id == str(data.agent_id), Agent.user_id == user.id,
                                         Agent.workspace_id == tenant, Agent.enabled.is_(True)))
        if a is None:
            raise HTTPException(404, "agent_not_found")
        targets = sorted({str(w) for w in data.dev_workspace_ids})
        for wid in targets:
            get_workspace(db, tenant, wid)
        ident = str(uuid4())
        token = f"sdt1_{tenant}.{ident}.{secrets.token_urlsafe(32)}"
        g = Grant(id=ident, workspace_id=tenant, agent_id=a.id, secret_hash=sha256(token.encode()).hexdigest(),
                  scopes=sorted(set(data.scopes)), dev_workspace_ids=targets,
                  expires_at=utcnow() + timedelta(days=data.expires_in_days))
        db.add(g)
        db.flush()
        result = {**grant_info(g), "token": token}
        db.commit()
        return result


@router.get("/grants")
def list_grants(user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        rows = db.scalars(select(Grant).where(Grant.workspace_id == tenant).order_by(Grant.created_at.desc()))
        return {"items": [grant_info(g) for g in rows]}


@router.delete("/grants/{grant_id}", status_code=204)
def revoke(grant_id: UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        g = db.scalar(select(Grant).where(Grant.id == str(grant_id), Grant.workspace_id == tenant).with_for_update())
        if g is None:
            raise HTTPException(404, "grant_not_found")
        g.revoked_at = g.revoked_at or utcnow()
        db.commit()


@router.get("/grants/{grant_id}/audit")
def audit(grant_id: UUID, limit: int = Query(60, ge=1, le=100),
          user: User = Depends(current_user), db: Session = Depends(get_db)):
    with _tenant(db, user) as tenant:
        g = db.scalar(select(Grant.id).where(Grant.id == str(grant_id), Grant.workspace_id == tenant))
        if g is None:
            raise HTTPException(404, "grant_not_found")
        rows = db.scalars(select(Call).where(Call.workspace_id == tenant, Call.grant_id == g)
                          .order_by(Call.created_at.desc(), Call.id.desc()).limit(limit))
        return {"items": [{"agentId": c.agent_id, "operation": c.operation, "outcome": c.outcome,
                           "createdAt": aware_utc(c.created_at)} for c in rows]}


@contextmanager
def authenticated(db, credentials):
    token = credentials.credentials if credentials else ""
    if not token.startswith("sdt1_") or len(token) > 180:
        raise HTTPException(401, "invalid_dev_grant")
    try:
        tenant, grant_id, secret = token[5:].split(".")
        if str(UUID(tenant)) != tenant or str(UUID(grant_id)) != grant_id or len(secret) != 43 or not token.isascii():
            raise ValueError()
    except ValueError:
        raise HTTPException(401, "invalid_dev_grant") from None
    # The tenant in the presented token is only an RLS lookup hint; validate the whole token hash.
    with workspace_scope(tenant):
        apply_workspace_scope(db.connection())
        g = db.scalar(select(Grant).where(Grant.workspace_id == tenant, Grant.id == grant_id).with_for_update(read=True))
        if (not g or not compare_digest(g.secret_hash, sha256(token.encode()).hexdigest()) or g.revoked_at
                or aware_utc(g.expires_at) <= utcnow()):
            raise HTTPException(401, "invalid_dev_grant")
        a = db.scalar(select(Agent).where(Agent.id == g.agent_id, Agent.workspace_id == tenant).with_for_update(read=True))
        if not a or not a.enabled:
            raise HTTPException(403, "agent_disabled")
        yield tenant, g, a


def available(scope):
    return not scope.startswith("ticket:") or runtime_mode.runtime_config.dev_inbox_enabled


@router.get("/catalog")
def catalog(credentials=Depends(bearer), db: Session = Depends(get_db)):
    with authenticated(db, credentials) as (_, g, _):
        return {"version": 1, "devWorkspaceIds": g.dev_workspace_ids, "tools": [
            {"name": name, "description": desc, "inputSchema": cls.model_json_schema(by_alias=True)}
            for name, (scope, cls, desc) in TOOLS.items() if scope in g.scopes and available(scope)
        ]}


def dump(value):
    return value.model_dump(mode="json", by_alias=True)


def _attempt_summary(attempt):
    fields = {"dispatchId", "checkoutId", "attempt", "state", "startedAt", "receiptReceived", "headSha"}
    return {k: v for k, v in attempt.items() if k in fields}


def invoke(db, tenant, g, agent, name, args):
    if name == "ticket_list":
        filters = {"type": args.type, "label": args.label, "q": args.q}
        rows, cursor = inbox.list_tickets(db, tenant, args.status, str(args.cursor) if args.cursor else None, args.limit, **filters)
        return {"items": [dump(TicketSummary.model_validate(t)) for t in rows], "nextCursor": cursor,
                "counts": inbox.counts(db, tenant, **filters)}
    if name == "ticket_get":
        tid = str(args.ticket_id)
        ticket = dump(TicketDetail.model_validate(inbox.get_ticket(db, tenant, tid)))
        ticket.pop("linkedRuns", None)
        ticket["permalink"] = f"/dev-inbox?ticket={tid}"
        if "workspace:receipt:read" in g.scopes and g.dev_workspace_ids:
            from ..dev_workspaces.action_graph import ticket_links
            fields = {"workspaceId", "generation", "actionNodeId", "runId", "taskId", "state"}
            ticket["linkedRuns"] = [
                {**{k: v for k, v in link.items() if k in fields},
                 "attempts": [_attempt_summary(a) for a in link["attempts"]]}
                for link in map(dump, ticket_links(db, tenant, tid, allowed_workspace_ids=g.dev_workspace_ids))
            ]
        rows, before = inbox.list_events(db, tenant, tid, args.before, args.limit)
        return {"ticket": ticket, "events": [dump(EventsOut.model_validate(e)) for e in rows], "nextBefore": before}
    if name == "ticket_create":
        t, _ = inbox.create(db, tenant, args, actor=inbox.Actor.agent(agent.id, agent.name, scopes=g.scopes))
        return {"ticketId": t.id, "revision": t.revision}
    if name in TICKET_EVENTS:
        data = AddEvent(kind=TICKET_EVENTS[name][0], **args.model_dump(by_alias=True, exclude={"ticket_id"}))
        e, _ = inbox.append(db, tenant, str(args.ticket_id), inbox.Actor.agent(agent.id, agent.name, scopes=g.scopes), data)
        return {"ticketId": e.ticket_id, "eventId": e.id, "revision": e.revision}

    from ..dev_workspaces.action_graph import DraftNode, GraphUpdate, read_graph, save_graph
    wid = str(args.workspace_id)
    if name == "workspace_propose":
        # Serialize with human graph saves. Agent proposals append only; even a
        # current revision or a write-only grant is not permission to replace another draft.
        get_workspace(db, tenant, wid, lock=True)
        previous = read_graph(db, tenant, wid, args.generation)
        if args.expected_revision != previous.revision:
            raise RegistryError(409, "graph_revision_conflict")
        if set(n.id for n in previous.nodes) & set(n.id for n in args.nodes):
            raise RegistryError(409, "proposal_node_already_exists")
        kept = [n.model_dump(mode="json", by_alias=True, include=set(DraftNode.model_fields)) for n in previous.nodes]
        graph = save_graph(db, tenant, wid, GraphUpdate.model_validate({
            "generation": args.generation, "expectedRevision": args.expected_revision,
            "nodes": kept + [dump(n) for n in args.nodes],
        }))
        return {"workspaceId": wid, "generation": args.generation, "revision": graph.revision}
    graph = dump(read_graph(db, tenant, wid, args.generation))
    result = {"workspaceId": wid, "generation": args.generation, "revision": graph["revision"]}
    if name == "workspace_graph":
        fields = {"id", "title", "prompt", "acceptanceCriteria", "dependsOn", "agentProvider", "model"}
        if "ticket:read" in g.scopes and available("ticket:read"):
            fields.add("sourceTicketId")
        result["nodes"] = [{k: v for k, v in n.items() if k in fields} for n in graph["nodes"]]
    else:
        result["nodes"] = [{"id": n["id"], "attempts": [_attempt_summary(a) for a in n.get("attempts", [])]}
                           for n in graph["nodes"]]
    return result


@router.post("/call/{name}")
def call(name: str, arguments: dict, credentials=Depends(bearer), db: Session = Depends(get_db)):
    with authenticated(db, credentials) as (tenant, g, agent):
        audit_keys = dict(workspace_id=tenant, agent_id=agent.id, grant_id=g.id)
        operation = name if name in TOOLS else "unknown"
        try:
            if name not in TOOLS:
                raise HTTPException(404, "unknown_dev_tool")
            scope, schema, _ = TOOLS[name]
            if scope not in g.scopes or not available(scope):
                raise HTTPException(403, "scope_denied")
            # Complete field validation happens on both first use and replay.
            args = schema.model_validate(arguments)
            wid = getattr(args, "workspace_id", None)
            if wid is not None and str(wid) not in g.dev_workspace_ids:
                raise HTTPException(404, "workspace_not_found")
            if name == "workspace_propose" and any(n.source_ticket_id for n in args.nodes):
                if "ticket:read" not in g.scopes or not available("ticket:read"):
                    raise HTTPException(403, "link_requires_ticket_read")

            key = getattr(args, "request_key", None)
            if key is not None:
                body_hash = sha256(json.dumps(dump(args), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
                idx = dict(workspace_id=tenant, agent_id=agent.id, operation=name, request_key=str(key))
                created = db.scalar(insert(Call).values(**idx, grant_id=g.id, body_hash=body_hash, outcome="ok")
                                    .on_conflict_do_nothing(index_elements=list(idx)).returning(Call.id))
                record = db.scalars(select(Call).filter_by(**idx)).one()
                if not created:
                    if record.body_hash != body_hash:
                        raise HTTPException(409, "dev_tool_request_changed")
                    result = record.receipt
                    db.add(Call(**audit_keys, operation=name, outcome="replayed"))
                else:
                    result = record.receipt = invoke(db, tenant, g, agent, name, args)
            else:
                result = invoke(db, tenant, g, agent, name, args)
                db.add(Call(**audit_keys, operation=name, outcome="ok"))
            db.commit()
            return result
        except (RegistryError, HTTPException, ValidationError) as exc:
            db.rollback()  # including any idempotency reservation made by this failed attempt
            if isinstance(exc, HTTPException):
                err = exc
            elif isinstance(exc, RegistryError):
                err = HTTPException(exc.status_code, exc.code)
            else:
                err = HTTPException(422, "invalid_tool_arguments")
            db.add(Call(**audit_keys, operation=operation, outcome=f"rejected_{err.status_code}"))
            db.commit()
            raise err from None
