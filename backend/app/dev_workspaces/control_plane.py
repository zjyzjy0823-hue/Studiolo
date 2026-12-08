"""Fleet control orchestration. Input is never persisted, queued for later, or replayed."""
import asyncio
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from time import monotonic
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from pydantic import Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import runtime_mode
from ..fleet.hub import WORKSPACE_PRIVATE_OUTPUT_V1, ConnectedNode, FleetRelayHub, fleet_hub
from ..models import utcnow
from ..security import authenticate_user_jwt
from ..tenancy import apply_workspace_scope, workspace_scope
from ..utils.time import aware_utc
from ..workspaces import get_personal_workspace
from . import control_lease as leases
from .schemas import _Input
from .service import RegistryError


ACQUIRE = "workspace.control.acquire"
RENEW = "workspace.control.renew"
RELEASE = "workspace.control.release"
TERMINAL = "workspace.terminal.action"
COMMANDS = {ACQUIRE: leases.Target, RENEW: leases.FencedTarget, RELEASE: leases.FencedTarget,
            TERMINAL: leases.TerminalAction}
MAX_PENDING = 256
RPC_SECONDS = 6
DB = Callable[[], AbstractContextManager[Session]]


class ClaimInput(_Input):
    connection_id: UUID
    node_epoch: str = Field(min_length=1, max_length=64)


@dataclass(frozen=True)
class Pending:
    actor: leases.Actor
    target: leases.FencedTarget
    node: ConnectedNode
    epoch: str
    binding: dict
    deadline: float


class ControlPlane:
    def __init__(self, hub: FleetRelayHub):
        self.hub = hub
        # Only the process that owns both Fleet sockets can deliver input.
        # A Core restart discards this transient permit set, never replays it.
        self._pending: dict[str, Pending] = {}
        self._grant_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._delivery_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._recent: OrderedDict[tuple[leases.Actor, str], None] = OrderedDict()

    @staticmethod
    def _db(db_open: DB, actor: leases.Actor, operation, token: str | None = None):
        with db_open() as db, workspace_scope(actor.tenant):
            if token is not None:
                user = authenticate_user_jwt(token, db)
                if user is None or user.id != actor.user_id or get_personal_workspace(db, user).id != actor.tenant:
                    raise RegistryError(401, "workspace_control_auth_expired")
            apply_workspace_scope(db.connection())
            result = operation(db)
            db.commit()
            return result

    async def _is_current(self, actor: leases.Actor, node: ConnectedNode) -> bool:
        return (await self.hub.is_client_online(actor.tenant, actor.client_id)
                and await self.hub.get_online_node(actor.tenant, node.node_id) is node)

    async def handle(self, db_open: DB, actor: leases.Actor, token: str, frame: dict) -> dict:
        req = frame.get("requestId")
        reply = {"type": "WorkspaceControlResult", "requestId": req if isinstance(req, str) and len(req) <= 128 else None}
        cmd = frame.get("type")
        try:
            if not runtime_mode.runtime_config.workspace_control_enabled:
                raise RegistryError(409, "workspace_control_disabled")
            if (not isinstance(req, str) or not 1 <= len(req) <= 128
                    or set(frame) != {"type", "requestId", "body"} or cmd not in COMMANDS):
                raise RegistryError(422, "workspace_control_invalid")
            target = COMMANDS[cmd].model_validate(frame["body"])
            if not await self.hub.is_client_online(actor.tenant, actor.client_id):
                raise RegistryError(409, "workspace_control_client_disconnected")
            if cmd == RELEASE:
                lock = self._delivery_locks.setdefault((actor.tenant, str(target.dev_workspace_id)), asyncio.Lock())
                async with lock:
                    result = await run_in_threadpool(self._db, db_open, actor, lambda db: leases.release(db, actor, target), token)
                    return {**reply, "ok": True, "lease": result}
            entry = await run_in_threadpool(
                self._db, db_open, actor, lambda db: leases.target_entry(db, actor.tenant, target), token,
            )
            node = await self.hub.get_online_node(actor.tenant, entry.ref.nodeId)
            if node is None:
                raise RegistryError(409, "node_offline")
            features = node.live_adapter_capabilities.get(entry.ref.provider, ())
            if (leases.CONTROL_FEATURE not in features or WORKSPACE_PRIVATE_OUTPUT_V1 not in features
                    or isinstance(target, leases.TerminalAction)
                    and target.action == "attach" and "workspace.terminal.attach.v1" not in features):
                raise RegistryError(409, "workspace_control_node_unsupported")
            ident = str(target.dev_workspace_id)
            binding = {k: v for k, v in entry.frame(ident).items() if k != "type"}
            if cmd in (ACQUIRE, RENEW):
                # Serialize probes as well as durable grants for a workspace.
                # A slower observation of an old Node epoch must not supersede
                # a newer successful acquire on this Core's live connection.
                lock = self._grant_locks.setdefault((actor.tenant, ident), asyncio.Lock())
                async with lock:
                    if not await self._is_current(actor, node):
                        raise RegistryError(409, "workspace_control_connection_changed")
                    receipt = await self.hub.call_node_rpc(actor.tenant, node.node_id, {
                        "type": "workspace.control.probe", "connectionId": node.connection_id, "binding": binding,
                    }, expected_connection=node, timeout=RPC_SECONDS)
                    epoch = receipt.get("nodeEpoch")
                    if (receipt.get("ok") is not True or receipt.get("binding") != binding
                            or not isinstance(epoch, str) or not 1 <= len(epoch) <= 64):
                        raise RegistryError(409, "workspace_control_node_unverified")
                    if not await self._is_current(actor, node):
                        raise RegistryError(409, "workspace_control_connection_changed")
                    async with self._delivery_locks.setdefault((actor.tenant, ident), asyncio.Lock()):
                        grant = await run_in_threadpool(self._db, db_open, actor, lambda db: (
                            leases.acquire(db, actor, target, entry, node.connection_id, epoch) if cmd == ACQUIRE
                            else leases.renew(db, actor, target, node.connection_id, epoch)
                        ), token)
                    if not await self._is_current(actor, node):
                        raise RegistryError(409, "workspace_control_connection_changed")
                    return {**reply, "ok": True, "lease": grant}
            assert isinstance(target, leases.TerminalAction)
            result = await self._terminal(db_open, actor, token, req, node, binding, target)
            return {**reply, **result}
        except ValidationError:
            return {**reply, "ok": False, "code": "workspace_control_invalid"}
        except RegistryError as exc:
            return {**reply, "ok": False, "code": exc.code}

    async def _terminal(self, db_open, actor, token, request_id, node, binding, target):
        def authority(db):
            entry, lease = leases.authorize(db, actor, target, node.connection_id)
            if any(entry.frame(str(target.dev_workspace_id)).get(k) != v for k, v in binding.items()):
                raise RegistryError(409, "binding_changed")
            return lease.node_epoch

        epoch = await run_in_threadpool(self._db, db_open, actor, authority, token)
        if len(self._pending) >= MAX_PENDING or not await self._is_current(actor, node):
            raise RegistryError(409, "workspace_control_unavailable")
        op = str(uuid4())
        if (actor, request_id) in self._recent:
            raise RegistryError(409, "workspace_control_duplicate_action")
        self._recent[(actor, request_id)] = None
        if len(self._recent) > 2048:
            self._recent.popitem(last=False)
        self._pending[op] = Pending(actor, target, node, epoch, binding, monotonic() + RPC_SECONDS)
        try:
            message = target.model_dump(
                mode="json", by_alias=True, exclude_none=True, include={"action", "terminal_id", "rows", "cols", "data"},
            )
            result = await self.hub.call_node_rpc(actor.tenant, node.node_id, {
                "type": "workspace.control.action", "connectionId": node.connection_id, "actionId": op,
                "binding": binding, "nodeEpoch": epoch, "terminal": message,
            }, expected_connection=node, timeout=RPC_SECONDS)
            if not await self._is_current(actor, node) or result.get("code") in {
                "rpc_timeout", "node_disconnected", "node_offline",
            }:
                raise RegistryError(409, "workspace_control_action_unconfirmed")
            if result.get("ok") is not True:
                code = result.get("code")
                allowed = {"workspace_control_action_denied", "workspace_control_epoch_changed",
                           "workspace_control_connection_changed", "workspace_control_terminal_unavailable",
                           "workspace_control_action_unconfirmed"}
                raise RegistryError(409, code if code in allowed else "workspace_control_action_denied")
            # Restrict Node reply projection; do not forward arbitrary text or routing metadata.
            terminal = result.get("terminal")
            if not isinstance(terminal, dict) or not isinstance(terminal.get("terminalId"), str):
                raise RegistryError(409, "workspace_control_action_unconfirmed")
            return {"ok": True, "terminal": {"terminalId": terminal["terminalId"], "pty": terminal.get("pty") is True}}
        finally:
            self._pending.pop(op, None)

    async def relay_terminal_output(self, db_open: DB, source: ConnectedNode, wire: dict) -> None:
        if not runtime_mode.runtime_config.workspace_control_enabled:
            return
        try:
            packet = leases.TerminalReadFrame.model_validate(wire)
            if WORKSPACE_PRIVATE_OUTPUT_V1 not in source.live_adapter_capabilities.get(packet.provider, ()):
                return
            # Grants/releases and delivery authorization serialize, but no
            # holder of this lock waits for an RPC on the same Node reader.
            key = (source.workspace_id, str(packet.dev_workspace_id))
            async with self._delivery_locks.setdefault(key, asyncio.Lock()):
                def recipient():
                    with db_open() as db, workspace_scope(source.workspace_id):
                        apply_workspace_scope(db.connection())
                        return leases.terminal_output_recipient(
                            db, source.workspace_id, source.node_id, source.connection_id, source.user_id, packet,
                        )
                client_id = await run_in_threadpool(recipient)
                if client_id:
                    outbound = packet.model_dump(mode="json", by_alias=True, exclude_none=True,
                                                 exclude={"node_epoch", "checkout_id"})
                    await self.hub.queue_private_terminal_output(source, client_id, {**outbound, "nodeId": source.node_id})
        except (ValidationError, RegistryError, SQLAlchemyError):
            # Invalid/unknown per-packet authority, including unavailable DB: drop without logging bytes.
            return

    async def claim(self, db_open: DB, tenant: str, node_id: str, operation_id: str, claim: ClaimInput) -> dict:
        permit = self._pending.get(operation_id)
        if (permit is None or permit.actor.tenant != tenant or permit.node.node_id != node_id
                or permit.node.connection_id != str(claim.connection_id) or permit.epoch != claim.node_epoch
                or permit.deadline <= monotonic() or not await self._is_current(permit.actor, permit.node)):
            raise RegistryError(409, "workspace_control_action_denied")
        # Consume before authorization. A failed/stale claim is not retryable.
        if self._pending.pop(operation_id, None) is not permit:
            raise RegistryError(409, "workspace_control_action_denied")

        def authorize(db):
            entry, lease = leases.authorize(db, permit.actor, permit.target, permit.node.connection_id, permit.epoch)
            if any(entry.frame(str(permit.target.dev_workspace_id)).get(k) != v for k, v in permit.binding.items()):
                raise RegistryError(409, "binding_changed")
            ttl = int((aware_utc(lease.expires_at) - utcnow()).total_seconds() * 1000)
            return min(1000, ttl)

        lifetime = await run_in_threadpool(self._db, db_open, permit.actor, authorize)
        if lifetime <= 0 or permit.deadline <= monotonic() or not await self._is_current(permit.actor, permit.node):
            raise RegistryError(409, "workspace_control_action_denied")
        # This claim is the linearization point, not a promise the write happened.
        return {"admitted": True, "maxEffectMs": lifetime}

    async def client_disconnected(self, db_open: DB, actor: leases.Actor) -> None:
        await run_in_threadpool(self._db, db_open, actor, lambda db: leases.disconnect(db, actor))


workspace_control = ControlPlane(fleet_hub)
