"""Fleet 多设备控制节点管理、加密分块传输及双向 WebSocket 中继路由。"""

import asyncio
from contextlib import contextmanager
from datetime import date
import hashlib
import json
import logging
from pathlib import Path
import secrets
import stat
from threading import Lock
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..database import get_db
from ..dev_workspaces.control_lease import Actor as ControlActor
from ..dev_workspaces.control_plane import COMMANDS as WORKSPACE_CONTROL_COMMANDS, workspace_control
from ..models import AgentNode, User, utcnow
from ..security import authenticate_node_token, authenticate_user_jwt, bearer, current_user, node_from_token
from ..tenancy import workspace_scope
from ..utils.time import iso_utc
from ..workspaces import get_personal_workspace
from . import blobs, chat_history, media, usage
from .chat_ingest import ChatBatchInput, ChatBatchOut, ingest_batch
from .execution_hosts import explicit_ready_providers, ready_adapter_capabilities
from .hub import (
    ALLOWED_NODE_EVENTS, SESSION_EVENTS_V1, WORKSPACE_PRIVATE_OUTPUT_V1, ConnectedNode, fleet_hub, supports_session_events,
)
from .media_policy import (
    EXPLICIT_MEDIA_TYPES, FORCE_ATTACHMENT_MIMES, MAX_PREVIEW_BYTES, SANDBOX_CSP, SANDBOX_CSP_MIMES,
    is_sensitive_path,
)
from .schemas import (
    AdapterInfo,
    BlobCommitInput,
    BlobEndpointsOut,
    BlobInitInput,
    BlobOut,
    MAX_CHUNK_BYTES,
    NodeCreateInput,
    NodeHelloPayload,
    NodeOut,
    NodePatchInput,
    NodeTokenOut,
    SessionEventsSinceInput,
    SessionListInput,
    SessionOlderInput,
    SessionSnapshotInput,
    SubscriptionQuota,
    TransferEndpoint,
    valid_uuid,
)

router = APIRouter(prefix="/api/v1/fleet", tags=["fleet"])
ws_router = APIRouter(tags=["fleet-ws"])
logger = logging.getLogger(__name__)


def _node_to_out(item: AgentNode, *, live_online: bool | None = None) -> NodeOut:
    status = "online" if live_online else ("revoked" if item.revoked_at is not None else item.runtime_status)
    return NodeOut(
        id=item.id,
        workspaceId=item.workspace_id,
        name=item.name,
        platform=item.platform,
        hostname=item.hostname,
        status=status,
        tokenLast4=item.token_last4,
        tokenCreatedAt=iso_utc(item.token_created_at) if item.token_created_at else None,
        revokedAt=iso_utc(item.revoked_at) if item.revoked_at else None,
        allowedRoots=list(item.allowed_roots_json or []),
        adapters=[AdapterInfo.model_validate(a) for a in (item.adapters_json or [])],
        transferEndpoints=[TransferEndpoint.model_validate(e) for e in (item.transfer_endpoints_json or [])],
        lastSeenAt=iso_utc(item.last_seen_at) if item.last_seen_at else None,
        createdAt=iso_utc(item.created_at),
        updatedAt=iso_utc(item.updated_at),
    )


def _owned_node(db: Session, workspace_id: str, node_id: str) -> AgentNode:
    try:
        valid_id = valid_uuid(node_id)
    except ValueError as exc:
        raise HTTPException(404, "Node not found") from exc
    node = db.scalar(select(AgentNode).where(AgentNode.id == valid_id, AgentNode.workspace_id == workspace_id))
    if node is None:
        raise HTTPException(404, "Node not found")
    return node


def _fleet_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> tuple[str, str, int, str]:
    """统一鉴权依赖：允许工作区内的用户 JWT 或有效 sn_live_ 节点凭证存取分块文件。"""
    if credentials is None:
        raise HTTPException(401, "Authentication required")
    secret = credentials.credentials
    if secret.startswith("sn_live_"):
        node = authenticate_node_token(secret, db)
        if node is None:
            raise HTTPException(401, "Invalid node credential")
        return ("node", node.id, node.user_id, node.workspace_id)
    user = authenticate_user_jwt(secret, db)
    if user is None:
        raise HTTPException(401, "Invalid or expired token")
    workspace = get_personal_workspace(db, user)
    return ("user", str(user.id), user.id, workspace.id)


@router.post("/ingest/batch", response_model=ChatBatchOut, dependencies=[Depends(runtime_mode.require_core_mode)])
def ingest_chat_batch(
    payload: ChatBatchInput,
    node: AgentNode = Depends(node_from_token),
    db: Session = Depends(get_db),
) -> ChatBatchOut:
    with workspace_scope(node.workspace_id):
        result = ingest_batch(db, node, payload)
        db.commit()
        return result


CLIENT_DEBUG_LOG_MAX_BYTES = 5 * 1024 * 1024
_client_debug_log_lock = Lock()


def _require_client_debug_log() -> None:
    settings = runtime_mode.runtime_config
    if settings.mode == "core" and not settings.client_debug_log:
        raise HTTPException(404, "Not Found")


@router.post("/_debug/client-log", status_code=204, dependencies=[Depends(_require_client_debug_log)])
def client_debug_log(payload: dict[str, Any], user: User = Depends(current_user)) -> Response:
    """客户端调试上报：把 JSON 追加写入 ~/.hermes/logs/studiolo-client-debug.log（排查用）。"""
    entry = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    if len(entry) > CLIENT_DEBUG_LOG_MAX_BYTES:
        raise HTTPException(413, "Log entry too large")
    log_path = Path.home() / ".hermes" / "logs" / "studiolo-client-debug.log"
    with _client_debug_log_lock:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            size = log_path.stat().st_size
        except FileNotFoundError:
            size = 0
        if size + len(entry) > CLIENT_DEBUG_LOG_MAX_BYTES:
            log_path.replace(log_path.with_suffix(".log.1"))
        with log_path.open("ab") as handle:
            handle.write(entry)
    return Response(status_code=204)


INBOX_DIR_NAME = ".studiolo-inbox"


def _within_preview_roots(target: Path, roots: list[str]) -> bool:
    for root in roots:
        try:
            candidate = Path(root).expanduser()
            if candidate.is_absolute() and target.is_relative_to(candidate.resolve(strict=True)):
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _require_local_inbox_preview() -> None:
    if runtime_mode.runtime_config.mode == "core":
        raise HTTPException(404, "Not Found")


@router.get("/inbox/preview", response_class=FileResponse, dependencies=[Depends(_require_local_inbox_preview)])
def inbox_preview(
    node_id: str,
    path: str,
    request: Request,
    download: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Serve an allowlisted attachment from a node's workspace on this host."""
    node = db.scalar(select(AgentNode).where(AgentNode.id == node_id, AgentNode.user_id == user.id))
    if node is None or node.revoked_at is not None:
        raise HTTPException(404, "Not found")
    roots = [root for root in (node.allowed_roots_json or []) if isinstance(root, str) and root.strip()]
    if not roots:
        raise HTTPException(404, "Not found")
    try:
        requested = Path(path).expanduser()
        target = requested.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404, "Not found") from None
    if not _within_preview_roots(target, roots):
        raise HTTPException(404, "Not found")
    if request.app.state.inbox_preview_strict_inbox and INBOX_DIR_NAME not in target.parts:
        raise HTTPException(404, "Not found")
    if is_sensitive_path(requested) or is_sensitive_path(target):
        raise HTTPException(404, "Not found")
    media_type = EXPLICIT_MEDIA_TYPES.get(target.suffix.lower())
    if media_type is None:
        raise HTTPException(415, "Unsupported file type")
    try:
        info = target.stat()
    except OSError:
        raise HTTPException(404, "Not found") from None
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(404, "Not found")
    if info.st_size > MAX_PREVIEW_BYTES:
        raise HTTPException(413, "File too large")

    disposition = "attachment" if download or media_type in FORCE_ATTACHMENT_MIMES else "inline"
    headers = {
        "Cache-Control": "private, no-cache, no-transform",
        "X-Content-Type-Options": "nosniff",
    }
    if media_type in SANDBOX_CSP_MIMES:
        headers["Content-Security-Policy"] = SANDBOX_CSP
    response = FileResponse(
        target, media_type=media_type, headers=headers, stat_result=info,
        filename=target.name, content_disposition_type=disposition,
    )
    validators = [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]
    if "*" in validators or response.headers["ETag"] in validators:
        return Response(status_code=304, headers={
            **headers, "ETag": response.headers["ETag"], "Last-Modified": response.headers["Last-Modified"],
        })
    return response


@router.get("/nodes", response_model=list[NodeOut])
async def list_nodes(user: User = Depends(current_user), db: Session = Depends(get_db)):
    workspace = get_personal_workspace(db, user)
    rows = db.scalars(
        select(AgentNode).where(AgentNode.workspace_id == workspace.id).order_by(AgentNode.created_at.desc())
    ).all()
    out: list[NodeOut] = []
    for item in rows:
        online = await fleet_hub.get_online_node(workspace.id, item.id)
        out.append(_node_to_out(item, live_online=online is not None))
    return out


@router.get("/usage/daily")
def usage_daily(
    start: date, end: date, tz: str = Query(default="UTC", max_length=64),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    if not date.min < start <= end < date.max or (end - start).days >= 31:
        raise HTTPException(422, "Invalid usage date range (maximum 31 days)")
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(422, "Invalid time zone") from exc
    workspace = get_personal_workspace(db, user)
    return usage.daily_totals(db, workspace.id, start, end, zone)


@router.post("/nodes/{node_id}/subscription-quota", response_model=SubscriptionQuota)
async def read_subscription_quota(
    node_id: str, provider: Literal["codex", "opencode", "antigravity"] = "codex",
    user: User = Depends(current_user), db: Session = Depends(get_db),
    refresh: bool = False,
):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    connected = await fleet_hub.get_online_node(workspace.id, node.id)
    if connected is None or node.revoked_at is not None:
        return SubscriptionQuota(status="offline")
    if not any(
        adapter.get("provider") == provider and "subscription-quota" in adapter.get("capabilities", [])
        and (provider != "codex" or adapter.get("status") == "ready")
        for adapter in connected.adapters
    ):
        return SubscriptionQuota(status="unsupported")
    command: dict[str, Any] = {"type": "subscription.quota.read", "provider": provider}
    if provider == "antigravity" and refresh:
        command["refresh"] = True
    result = await fleet_hub.call_node_rpc(
        workspace.id, node.id, command, timeout=20 if provider == "antigravity" else 10,
    )
    if result.get("code") in ("node_offline", "node_disconnected"):
        return SubscriptionQuota(status="offline")
    try:
        return SubscriptionQuota.model_validate(result)
    except ValidationError:
        return SubscriptionQuota(status="unavailable")


async def _session_replay_rpc(
    node_id: str, method: str, payload: SessionSnapshotInput | SessionEventsSinceInput | SessionListInput | SessionOlderInput,
    user: User, db: Session, response: Response,
) -> dict[str, Any]:
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    response.headers["Cache-Control"] = "no-store"
    if isinstance(payload, (SessionSnapshotInput, SessionOlderInput)) and (
        payload.source == "core" or await fleet_hub.get_online_node(workspace.id, node.id) is None
    ):
        session = chat_history.find_session(db, node, payload.sessionId, payload.provider)
        if isinstance(payload, SessionSnapshotInput):
            return chat_history.build_snapshot(db, session)
        return chat_history.page_history(
            db, session, before_cursor=payload.beforeCursor,
            limit=payload.limit if "limit" in payload.model_fields_set else None,
        )
    if node.revoked_at is not None:
        return {"ok": False, "code": "node_offline", "error": "Target device node is offline"}
    # Session RPC results are opaque to Core, including the owner-generated epoch and seq.
    return await fleet_hub.call_node_rpc(
        workspace.id, node.id, {"type": method, **payload.model_dump(exclude_none=True)}, timeout=45,
    )


@router.post("/nodes/{node_id}/session/snapshot", response_model=None)
async def session_snapshot(
    node_id: str, payload: SessionSnapshotInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    return await _session_replay_rpc(node_id, "session.snapshot", payload, user, db, response)


@router.post("/nodes/{node_id}/session/older", response_model=None)
async def session_older(
    node_id: str, payload: SessionOlderInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    """P10：按 beforeCursor 翻更早一页（窗口化后的向上分页）。"""
    return await _session_replay_rpc(node_id, "session.older", payload, user, db, response)


@router.post("/nodes/{node_id}/session/events/since", response_model=None)
async def session_events_since(
    node_id: str, payload: SessionEventsSinceInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    return await _session_replay_rpc(node_id, "session.events.since", payload, user, db, response)


@router.post("/nodes/{node_id}/session/processes", response_model=None)
async def session_processes(
    node_id: str, payload: SessionListInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    return await _session_replay_rpc(node_id, "session.processes", payload, user, db, response)


@router.post("/nodes/{node_id}/session/subagents", response_model=None)
async def session_subagents(
    node_id: str, payload: SessionListInput, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    return await _session_replay_rpc(node_id, "session.subagents", payload, user, db, response)


@router.post("/nodes", status_code=201, response_model=NodeTokenOut)
def create_node(payload: NodeCreateInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    workspace = get_personal_workspace(db, user)
    now = utcnow()
    plaintext = "sn_live_" + secrets.token_urlsafe(32)
    node = AgentNode(
        id=str(uuid4()),
        user_id=user.id,
        workspace_id=workspace.id,
        name=payload.name,
        platform=payload.platform,
        hostname=payload.hostname,
        token_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
        token_last4=plaintext[-4:],
        token_created_at=now,
        runtime_status="offline",
        created_at=now,
        updated_at=now,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return NodeTokenOut(node=_node_to_out(node, live_online=False), nodeToken=plaintext)


@router.patch("/nodes/{node_id}", response_model=NodeOut)
async def update_node(
    node_id: str,
    payload: NodePatchInput,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    if payload.name is not None:
        node.name = payload.name
    if payload.platform is not None:
        node.platform = payload.platform
    if payload.hostname is not None:
        node.hostname = payload.hostname
    node.updated_at = utcnow()
    db.commit()
    db.refresh(node)
    online = await fleet_hub.get_online_node(workspace.id, node.id)
    return _node_to_out(node, live_online=online is not None)


@router.post("/nodes/{node_id}/token", response_model=NodeTokenOut)
async def rotate_node_token(node_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    await fleet_hub.kick_node(workspace.id, node.id, reason="token_rotated")
    plaintext = "sn_live_" + secrets.token_urlsafe(32)
    now = utcnow()
    node.token_hash = hashlib.sha256(plaintext.encode()).hexdigest()
    node.token_last4 = plaintext[-4:]
    node.token_created_at = now
    node.revoked_at = None
    node.runtime_status = "offline"
    node.updated_at = now
    db.commit()
    db.refresh(node)
    return NodeTokenOut(node=_node_to_out(node, live_online=False), nodeToken=plaintext)


@router.post("/nodes/{node_id}/revoke", response_model=NodeOut)
async def revoke_node_token(node_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    await fleet_hub.kick_node(workspace.id, node.id, reason="token_revoked")
    now = utcnow()
    node.token_hash = None
    node.token_last4 = None
    node.revoked_at = now
    node.runtime_status = "offline"
    node.updated_at = now
    db.commit()
    db.refresh(node)
    return _node_to_out(node, live_online=False)


@router.delete("/nodes/{node_id}", status_code=204)
async def delete_node(node_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, node_id)
    await fleet_hub.kick_node(workspace.id, node.id, reason="node_deleted")
    db.delete(node)
    db.commit()
    return Response(status_code=204)


@router.post("/media/resolve")
async def resolve_hermes_media(
    payload: media.MediaResolveInput, request: Request, response: Response,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    workspace = get_personal_workspace(db, user)
    node = _owned_node(db, workspace.id, payload.nodeId)
    if node.user_id != user.id:
        raise HTTPException(404, "Node not found")
    scope = (workspace.id, user.id, node.id)
    if node.revoked_at is not None:
        raise media.media_error("node_offline")
    db.close()
    connected = await fleet_hub.get_online_node(scope[0], scope[2])
    if connected is None:
        raise media.media_error("node_offline")
    if not any(
        adapter.get("provider") == "hermes" and media.CAPABILITY in adapter.get("capabilities", [])
        for adapter in connected.adapters
    ):
        raise media.media_error("media_unsupported")

    relay: media.MediaRelay = request.app.state.hermes_media
    transfer_id = relay.reserve(scope, payload)
    try:
        result = await fleet_hub.call_node_rpc(scope[0], scope[2], {
            "type": "hermes.media.relay",
            **payload.model_dump(),
            "nodeId": scope[2],
            "transferId": transfer_id,
            "maxBytes": relay.max_bytes,
        }, timeout=relay.timeout_seconds)
        # Fleet chat is scoped to the user's personal workspace. The authenticated
        # owning node is authoritative for native session and attachment membership.
        if result.get("ok") is not True or result.get("type") != "HermesMediaResult":
            code = result.get("code")
            raise media.media_error(code if isinstance(code, str) and code in media.MEDIA_ERRORS else "media_relay_failed")
        ticket = relay.issue(transfer_id, result)
        response.headers["Cache-Control"] = "no-store"
        return {"ticket": ticket, "expiresIn": relay.ticket_seconds, "sizeBytes": result["sizeBytes"]}
    finally:
        relay.discard(transfer_id)


@router.put("/media/relay/{transfer_id}", status_code=204)
async def accept_hermes_media_bytes(
    transfer_id: str, request: Request,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor), db: Session = Depends(get_db),
):
    db.close()
    relay: media.MediaRelay = request.app.state.hermes_media
    await relay.accept_bytes(transfer_id, actor, request)
    return Response(status_code=204)


@router.post("/media/redeem")
async def redeem_hermes_media(
    payload: media.MediaTicketInput, request: Request,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    workspace = get_personal_workspace(db, user)
    relay: media.MediaRelay = request.app.state.hermes_media
    transfer = relay.get_ticket(payload.ticket, workspace.id, user.id)
    node = _owned_node(db, workspace.id, transfer.scope[2])
    if node.user_id != user.id or node.revoked_at is not None:
        raise media.media_error("media_forbidden")
    db.close()
    as_json = request.headers.get("x-studiolo-media-link", "").strip() == "1"
    return relay.redeem(payload.ticket, transfer, as_json=as_json)


# ---------------- 加密分块文件总线（/chat 附件与后续 Shared Space 共用） ----------------


@router.post("/artifacts/init", status_code=201, response_model=BlobEndpointsOut)
async def init_artifact(
    payload: BlobInitInput,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    actor_kind, actor_id, user_id, workspace_id = actor
    blob = blobs.init_blob(
        db,
        user_id=user_id,
        workspace_id=workspace_id,
        uploader_kind=actor_kind,
        uploader_id=actor_id,
        payload=payload,
    )
    return BlobEndpointsOut(
        blob=blobs.blob_to_out(blob),
        endpoints=blobs.build_resolved_endpoints(blob, actor_id=actor_id),
    )


@router.put("/artifacts/{artifact_id}/chunks/{index}")
async def upload_artifact_chunk(
    artifact_id: str,
    index: int,
    request: Request,
    x_chunk_sha256: str | None = Header(default=None),
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, _, _, workspace_id = actor
    blob = blobs.get_workspace_blob(db, workspace_id, artifact_id)
    raw = await request.body()
    if len(raw) > MAX_CHUNK_BYTES:
        raise HTTPException(413, "Chunk exceeds maximum limit")
    written = blobs.store_chunk(blob, index, raw, expected_sha256=x_chunk_sha256)
    return {"artifactId": blob.id, "chunkIndex": index, "bytesWritten": written}


@router.post("/artifacts/{artifact_id}/commit", response_model=BlobOut)
def commit_artifact(
    artifact_id: str,
    payload: BlobCommitInput | None = None,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, _, _, workspace_id = actor
    blob = blobs.get_workspace_blob(db, workspace_id, artifact_id)
    committed = blobs.commit_blob(db, blob, payload)
    return blobs.blob_to_out(committed)


@router.get("/artifacts/{artifact_id}", response_model=BlobOut)
def get_artifact(
    artifact_id: str,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, _, _, workspace_id = actor
    return blobs.blob_to_out(blobs.get_workspace_blob(db, workspace_id, artifact_id))


@router.get("/artifacts/{artifact_id}/endpoints", response_model=BlobEndpointsOut)
async def get_artifact_endpoints(
    artifact_id: str,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, actor_id, _, workspace_id = actor
    blob = blobs.get_workspace_blob(db, workspace_id, artifact_id)
    peer_eps: list[TransferEndpoint] = []
    if blob.uploader_kind == "node":
        online = await fleet_hub.get_online_node(workspace_id, blob.uploader_id)
        if online is not None:
            peer_eps = [TransferEndpoint.model_validate(ep) for ep in online.transfer_endpoints]
    return BlobEndpointsOut(
        blob=blobs.blob_to_out(blob),
        endpoints=blobs.build_resolved_endpoints(blob, actor_id=actor_id, peer_endpoints=peer_eps),
    )


@router.get("/artifacts/{artifact_id}/chunks/{index}")
def download_artifact_chunk(
    artifact_id: str,
    index: int,
    range_header: str | None = Header(default=None, alias="Range"),
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, _, _, workspace_id = actor
    blob = blobs.get_workspace_blob(db, workspace_id, artifact_id)
    return blobs.stream_chunk_response(blob, index, range_header=range_header)


@router.delete("/artifacts/{artifact_id}", status_code=204)
def delete_artifact(
    artifact_id: str,
    actor: tuple[str, str, int, str] = Depends(_fleet_actor),
    db: Session = Depends(get_db),
):
    _, _, _, workspace_id = actor
    blob = blobs.get_workspace_blob(db, workspace_id, artifact_id)
    blobs.delete_blob(db, blob)
    return Response(status_code=204)


# ---------------- WebSocket 实时控制面中继（零聊天正文持久化） ----------------


@contextmanager
def _open_ws_db(websocket: WebSocket):
    """按请求获取短生命周期数据库会话，兼容 dependency_overrides[get_db] 并避免阻塞连接池。"""
    provider = websocket.app.dependency_overrides.get(get_db, get_db)
    gen = provider()
    db = next(gen)
    try:
        yield db
    finally:
        gen.close()


def _read_ws_history(
    websocket: WebSocket, workspace_id: str, node_id: str, frame: dict[str, Any],
) -> dict[str, Any] | None:
    with _open_ws_db(websocket) as db:
        node = db.scalar(select(AgentNode).where(AgentNode.id == node_id, AgentNode.workspace_id == workspace_id))
        if node is None:
            return None

        provider = str(frame["provider"]) if frame.get("provider") else None
        reply = {"nodeId": node_id, "historySource": "core"}
        if frame.get("requestId"):
            reply["requestId"] = frame["requestId"]

        if frame["type"] == "sessions.list":
            page = max(1, int(frame.get("page") or 1))
            limit = max(1, int(frame.get("limit") or 30))
            sessions = chat_history.list_sessions(db, node, include_orch=frame.get("includeOrch") is True)
            if provider is not None:
                sessions = [session for session in sessions if session["provider"] == provider]
            return {**reply, "type": "SessionsSnapshot", "provider": provider or "mock",
                    "sessions": sessions[(page - 1) * limit:page * limit]}

        session_id = str(frame.get("sessionId") or "")
        session = chat_history.find_session(db, node, session_id, provider)
        raw_limit = frame.get("limit")
        before = frame.get("beforeCursor")
        history = chat_history.page_history(
            db, session, limit=int(raw_limit) if raw_limit is not None else None,
            before_cursor=str(before) if before is not None else None,
        )
        if frame.get("pagination"):
            # Legacy WS uses beforeCursor for the requested window and historyCursor for the next page.
            history["historyCursor"] = history["beforeCursor"]
            if not history.get("cursorExpired"):
                history["beforeCursor"] = before
        return {**reply, "type": "SessionHistory", "provider": session.provider if session else provider or "mock",
                "sessionId": session_id, **history}


def _persist_node_usage(websocket: WebSocket, workspace_id: str, node_id: str, frame: dict) -> None:
    try:
        with _open_ws_db(websocket) as db:
            usage.record_frame(db, workspace_id, node_id, frame)
    except SQLAlchemyError:
        logger.warning("Could not persist Fleet usage for node %s", node_id)


async def _recv_first_auth_frame(websocket: WebSocket) -> dict[str, Any] | None:
    try:
        frame = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
    except Exception:
        return None
    if not isinstance(frame, dict) or frame.get("type") != "auth":
        return None
    return frame


@ws_router.websocket("/ws/fleet/node")
async def fleet_node_ws(websocket: WebSocket):
    """AgentNode 反向认证长连入口（禁止在 Query 参数中传 Token）。"""
    if websocket.query_params.get("token"):
        await websocket.close(code=4401, reason="Token must not be passed in URL query")
        return

    await websocket.accept()
    auth_header = websocket.headers.get("authorization", "")
    token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    hello_raw: dict[str, Any] = {}
    if not token:
        frame = await _recv_first_auth_frame(websocket)
        if frame is None:
            await websocket.close(code=4401, reason="Missing auth frame")
            return
        token = str(frame.get("token") or "")
        if isinstance(frame.get("hello"), dict):
            hello_raw = frame["hello"]

    try:
        hello = NodeHelloPayload.model_validate(hello_raw)
    except ValidationError:
        await websocket.close(code=4400, reason="Invalid node hello metadata")
        return

    with _open_ws_db(websocket) as db:
        node = authenticate_node_token(token, db)
        if node is None:
            await websocket.close(code=4401, reason="Invalid node credential")
            return
        now = utcnow()
        if hello.hostname is not None:
            node.hostname = hello.hostname
        if hello.platform is not None:
            node.platform = hello.platform
        if hello.allowedRoots:
            node.allowed_roots_json = hello.allowedRoots
        if hello.adapters:
            node.adapters_json = [item.model_dump(mode="json") for item in hello.adapters]
        if hello.transferEndpoints:
            node.transfer_endpoints_json = [item.model_dump(mode="json") for item in hello.transferEndpoints]
        node.runtime_status = "online"
        node.last_seen_at = now
        node.updated_at = now
        db.commit()
        node_id = node.id
        workspace_id = node.workspace_id
        user_id = node.user_id
        node_name = node.name
        node_platform = node.platform
        adapters = list(node.adapters_json or [])
        roots = list(node.allowed_roots_json or [])
        endpoints = list(node.transfer_endpoints_json or [])

    conn = ConnectedNode(
        node_id=node_id,
        workspace_id=workspace_id,
        user_id=user_id,
        name=node_name,
        platform=node_platform,
        websocket=websocket,
        adapters=adapters,
        allowed_roots=roots,
        transfer_endpoints=endpoints,
        live_adapter_capabilities=ready_adapter_capabilities(hello.adapters),
        live_route_providers=explicit_ready_providers(hello.adapters),
    )
    await websocket.send_json({
        "type": "NodeReady", "nodeId": node_id, "workspaceId": workspace_id, "controlConnectionId": conn.connection_id,
        "serverCapabilities": [SESSION_EVENTS_V1, *(
            [WORKSPACE_PRIVATE_OUTPUT_V1] if runtime_mode.runtime_config.workspace_control_enabled else []
        )],
    })
    await fleet_hub.register_node(conn)

    try:
        while True:
            frame = await websocket.receive_json()
            if not isinstance(frame, dict):
                continue
            evt_type = str(frame.get("type") or "")
            if evt_type not in ALLOWED_NODE_EVENTS:
                continue
            if evt_type == "NodeHeartbeat":
                with _open_ws_db(websocket) as db:
                    item = db.get(AgentNode, node_id)
                    if item is None or item.revoked_at is not None:
                        await websocket.close(code=4401, reason="Credential revoked")
                        break
                    item.last_seen_at = utcnow()
                    if isinstance(frame.get("adapters"), list):
                        reports = [AdapterInfo.model_validate(a) for a in frame["adapters"]]
                        validated = [a.model_dump(mode="json") for a in reports]
                        item.adapters_json = validated
                        conn.adapters = validated
                        conn.live_adapter_capabilities = ready_adapter_capabilities(reports)
                        conn.live_route_providers = explicit_ready_providers(reports)
                    if isinstance(frame.get("transferEndpoints"), list):
                        validated_ep = [TransferEndpoint.model_validate(e).model_dump(mode="json") for e in frame["transferEndpoints"]]
                        item.transfer_endpoints_json = validated_ep
                        conn.transfer_endpoints = validated_ep
                    db.commit()
                continue

            if evt_type in ("OrchDispatchResult", "WorkspacePlanDraftResult"):
                rpc_id = str(frame.get("_rpcId") or "").strip()
                if rpc_id:
                    await fleet_hub.resolve_node_rpc(workspace_id, node_id, rpc_id, frame, websocket=websocket, result_type=evt_type)
                continue

            if evt_type in ("CronRpcResult", "SubscriptionQuotaResult", "HermesMediaResult", "SessionReplayResult",
                            "WorkspaceControlResult"):
                rpc_id = str(frame.get("_rpcId") or "").strip()
                payload = frame.get("result") if evt_type in ("SessionReplayResult", "WorkspaceControlResult") else frame
                if rpc_id and isinstance(payload, dict):
                    await fleet_hub.resolve_node_rpc(workspace_id, node_id, rpc_id, payload, websocket=websocket, result_type=evt_type)
                continue

            if evt_type == "TokenUsage" or (evt_type == "Completed" and isinstance(frame.get("usage"), dict)):
                await run_in_threadpool(_persist_node_usage, websocket, workspace_id, node_id, frame)

            if evt_type in ("TerminalOutput", "TerminalClosed"):
                tid = frame.get("terminalId")
                # Legacy unregistered terminals have 8 hex digits. A managed ID
                # (32) or any partial binding must never fall into legacy broadcast.
                if (any(k in frame for k in ("devWorkspaceId", "workspaceGeneration", "dispatchId", "checkoutId", "nodeEpoch"))
                        or isinstance(tid, str) and tid.startswith("term-") and len(tid) == 37):
                    await workspace_control.relay_terminal_output(lambda: _open_ws_db(websocket), conn, frame)
                    continue

            target_client_id = frame.pop("_clientConnId", None)
            outbound = {**frame, "nodeId": node_id}
            await fleet_hub.broadcast_node_event(
                workspace_id,
                outbound,
                target_client_id=target_client_id if evt_type in (
                    "SessionsSnapshot",
                    "SessionHistory",
                    "ContextSnapshot",
                    "SessionStreamReplay",
                    "ActiveRunsSnapshot",
                    "RunStopStatus",
                    "TerminalPreview",
                    "DuplicateIgnored",
                    "ModelsSnapshot",
                    "AgentsSnapshot",
                    "McpSnapshot",
                    "RulesSnapshot",
                    "FilesSnapshot",
                    "FilesTreeSnapshot",
                    "FileContentSnapshot",
                    "TrustPolicySnapshot",
                    "DiffSnapshot",
                ) else None,
            )
    except WebSocketDisconnect:
        pass
    finally:
        await fleet_hub.unregister_node(workspace_id, node_id, websocket)
        with _open_ws_db(websocket) as db:
            item = db.get(AgentNode, node_id)
            if item is not None:
                item.runtime_status = "offline"
                item.updated_at = utcnow()
                db.commit()


@ws_router.websocket("/ws/fleet/client")
async def fleet_client_ws(websocket: WebSocket):
    """桌面端/移动端浏览器 Fleet 控制台双向 WS（首帧 JWT 鉴权）。"""
    if websocket.query_params.get("token"):
        await websocket.close(code=4401, reason="Token must not be passed in URL query")
        return

    await websocket.accept()
    auth_header = websocket.headers.get("authorization", "")
    token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    session_events_v1 = False
    if not token:
        frame = await _recv_first_auth_frame(websocket)
        if frame is None:
            await websocket.close(code=4401, reason="Missing auth frame")
            return
        token = str(frame.get("token") or "")
        session_events_v1 = supports_session_events(frame.get("capabilities"))

    with _open_ws_db(websocket) as db:
        user = authenticate_user_jwt(token, db)
        if user is None:
            await websocket.close(code=4401, reason="Invalid or expired token")
            return
        workspace_id = get_personal_workspace(db, user).id

    async def read_history(node_id: str, frame: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return await run_in_threadpool(_read_ws_history, websocket, workspace_id, node_id, frame)
        except (TypeError, ValueError, OverflowError):
            return {"type": "Error", "code": "invalid_params", "nodeId": node_id, "requestId": frame.get("requestId")}
        except SQLAlchemyError:
            logger.warning("Could not read Fleet history for node %s", node_id)
            return {"type": "Error", "code": "history_unavailable", "nodeId": node_id, "requestId": frame.get("requestId")}

    conn_id = await fleet_hub.register_client(
        workspace_id, websocket, session_events_v1=session_events_v1,
        workspace_control=runtime_mode.runtime_config.workspace_control_enabled,
    )
    actor = ControlActor(workspace_id, user.id, conn_id)
    used_control = False
    try:
        while True:
            frame = await websocket.receive_json()
            if not isinstance(frame, dict):
                continue
            if str(frame.get("type")) in WORKSPACE_CONTROL_COMMANDS:
                used_control = runtime_mode.runtime_config.workspace_control_enabled
                try:
                    reply = await workspace_control.handle(lambda: _open_ws_db(websocket), actor, token, frame)
                except SQLAlchemyError:
                    logger.warning("Workspace control database unavailable")
                    reply = {"type": "WorkspaceControlResult", "ok": False, "code": "workspace_control_unavailable",
                             "requestId": frame.get("requestId")}
            else:
                reply = await fleet_hub.forward_client_command(workspace_id, conn_id, frame, read_history=read_history)
            if reply is not None:
                await fleet_hub.broadcast_workspace(workspace_id, reply, target_client_id=conn_id)
    except WebSocketDisconnect:
        pass
    finally:
        await fleet_hub.unregister_client(workspace_id, conn_id)
        if used_control:
            try:
                await workspace_control.client_disconnected(lambda: _open_ws_db(websocket), actor)
            except SQLAlchemyError:
                # The stale socket cannot claim input even if its row is not expired early.
                logger.warning("Could not expire a disconnected workspace control lease")
