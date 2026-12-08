"""Resolve a minimal workspace notification reference; it never grants access or control."""

import json
import re
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from .. import runtime_mode
from ..tenancy import apply_workspace_scope, workspace_scope
from . import session_recovery
from .schemas import Generation
from .service import RegistryError


_MAX_REFERENCE_BYTES = 512


def _canonical_uuid(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value,
    ):
        raise ValueError("Expected a hyphenated UUID")
    return value


ReferenceId = Annotated[UUID, BeforeValidator(_canonical_uuid)]


class WorkspaceHandoffReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    workspaceId: ReferenceId
    dispatchId: ReferenceId
    workspaceGeneration: Generation


class WorkspaceHandoffDestination(BaseModel):
    path: str


def _reject(status: int, code: str) -> HTTPException:
    return HTTPException(status_code=status, detail=code)


def require_workspace_handoff() -> None:
    if not runtime_mode.runtime_config.workspace_handoff_enabled:
        raise _reject(404, "workspace_handoff_unavailable")
    runtime_mode.require_core_mode()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate reference property")
        result[key] = value
    return result


async def parse_workspace_handoff(request: Request) -> WorkspaceHandoffReference:
    # Parse this untrusted envelope without reflecting unknown fields or raw JSON
    # in an ordinary request-validation error response.
    if request.url.query:
        raise _reject(422, "invalid_handoff_reference")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise _reject(415, "invalid_handoff_reference")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > _MAX_REFERENCE_BYTES:
            raise _reject(413, "invalid_handoff_reference")
        payload.extend(chunk)
    try:
        fields = json.loads(payload, object_pairs_hook=_unique_object)
        return WorkspaceHandoffReference.model_validate(fields)
    except (ValidationError, ValueError, RecursionError):
        raise _reject(422, "invalid_handoff_reference") from None


def resolve_workspace_handoff(
    db: Session, tenant: str, reference: WorkspaceHandoffReference,
) -> WorkspaceHandoffDestination:
    workspace, attempt = str(reference.workspaceId), str(reference.dispatchId)
    with workspace_scope(tenant):
        # Client token lookup has already opened the auth transaction. Set RLS
        # explicitly before querying any development workspace or attempt.
        apply_workspace_scope(db.connection())
        try:
            target = session_recovery.get_session(db, tenant, workspace, attempt).ref
        except RegistryError:
            raise _reject(404, "workspace_handoff_unavailable") from None

    if (target.dispatchId != attempt or target.workspaceGeneration != reference.workspaceGeneration
            or target.archiveOnlyReason in ("identity_conflict", "session_deleted")):
        raise _reject(404, "workspace_handoff_unavailable")
    # Use the existing app route. No external origin, credentials, provider
    # session identifier, message body, or mutating action is accepted or emitted.
    query = urlencode({"workspace": workspace, "session": attempt})
    return WorkspaceHandoffDestination(path=f"/dev-workspaces?{query}")
