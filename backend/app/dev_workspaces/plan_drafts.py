"""Ephemeral Hermes suggestions. This module cannot create a run or send an execution command."""
from contextlib import contextmanager
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import re
from threading import Lock
from typing import Annotated, Literal, Self, get_args
import unicodedata

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy.orm import Session

from ..fleet.execution_hosts import RouteProvider
from ..fleet.hub import ConnectedNode
from . import service


CAPABILITY = "workspace.plan_draft.v1"
TIMEOUT_SECONDS = 45
# Free text is not a secret detector. Do not enrich it from repo metadata, settings or history.
# Fail closed on paths, URLs, pasted credentials and formatting controls, in either direction.
_SENSITIVE = re.compile(
    r"(?:[/\\]|-----BEGIN |\bBearer\s+\S+|\bBasic\s+[A-Za-z0-9+=]{12,}|"
    r"(?<![A-Za-z0-9])(?:sk[-_]|(?:sn|nc|na|nd)_live_|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA)[A-Za-z0-9_-]{6,}|"
    r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"(?:api[ _-]?key|access[ _-]?key|pass(?:word|wd)|credential|secret|token|cookie|authorization|密钥|令牌|密码)"
    r"[\w -]{0,12}[\s\x22']*[:=：][\s\x22']*\S|"
    r"\b(?:https?|file|ssh|ftp|data):|\x60\x60\x60)",
    re.IGNORECASE,
)


def _plain(value: str) -> str:
    value = unicodedata.normalize("NFKC", value.replace("\r\n", " ").replace("\n", " ").replace("\t", " ")).strip()
    if (not value or _SENSITIVE.search(value)
            or any(unicodedata.category(c).startswith("C") for c in value)):
        raise ValueError("plain text only")
    return value


PlainText = Annotated[str, AfterValidator(_plain)]
TaskId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Goal(_Shape):
    goal: str = Field(min_length=1, max_length=2000)


class Recommendation(_Shape):
    nodeId: Annotated[str, StringConstraints(min_length=36, max_length=36)] | None
    provider: RouteProvider | None
    # No server-verified model inventory in this protocol version.
    model: None


class Task(_Shape):
    id: TaskId
    title: Annotated[PlainText, Field(min_length=1, max_length=160)]
    description: Annotated[PlainText, Field(min_length=1, max_length=1200)]
    dependsOn: list[TaskId] = Field(max_length=11)
    acceptanceCriteria: list[Annotated[PlainText, Field(min_length=1, max_length=240)]] = Field(min_length=1, max_length=6)
    recommendation: Recommendation


class Draft(_Shape):
    tasks: list[Task] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def dag(self) -> Self:
        graph = {t.id: t.dependsOn for t in self.tasks}
        # Reject JS prototype-sensitive IDs even when the browser uses ordinary object maps.
        if (len(graph) != len(self.tasks) or graph.keys() & {"constructor", "prototype"}
                or any(len(set(deps)) != len(deps) or set(deps) - graph.keys() for deps in graph.values())):
            raise ValueError("invalid graph")
        try:
            TopologicalSorter(graph).prepare()
        except CycleError:
            raise ValueError("invalid graph") from None
        return self


def sanitize_goal(goal: str) -> str:
    try:
        normalized = _plain(goal)
        if len(normalized) > 2000:
            raise ValueError
        return normalized
    except ValueError:
        raise service.RegistryError(422, "planner_goal_unsafe") from None


@dataclass(frozen=True)
class Binding:
    tenant: str
    node_id: str
    generation: int
    project_id: str


def binding(db: Session, tenant: str, workspace_id: str) -> Binding:
    workspace = service.get_workspace(db, tenant, workspace_id)
    if workspace.archived_at is not None:
        raise service.RegistryError(409, "workspace_archived")
    rows, _ = service.list_execution_hosts(
        db, tenant, workspace.project_id, node_id=workspace.desired_node_id, cursor=None, limit=1,
    )
    if not rows:
        raise service.RegistryError(503, "planner_unavailable")
    return Binding(tenant, workspace.desired_node_id, workspace.generation, workspace.project_id)


def candidates(connection: ConnectedNode | None) -> list[dict]:
    if (connection is None or "hermes" not in connection.live_route_providers
            or CAPABILITY not in connection.live_adapter_capabilities.get("hermes", ())):
        raise service.RegistryError(503, "planner_unavailable")
    return [
        {"nodeId": connection.node_id, "provider": provider, "models": []}
        for provider in get_args(RouteProvider)
        if connection.workspace_route(provider)[0] == "ready"
    ]


def parse_reply(reply: dict, allowed: list[dict]) -> Draft:
    # The hub produces untyped transport failures locally. Untrusted raw provider messages never reach clients.
    errors = {"rpc_timeout": (504, "planner_timeout"), "node_offline": (503, "planner_unavailable"),
              "node_disconnected": (503, "planner_unavailable"), "isolation_unsupported": (503, "planner_unavailable")}
    if reply.get("ok") is False and isinstance(reply.get("code"), str) and reply["code"] in errors:
        raise service.RegistryError(*errors[reply["code"]])
    if (set(reply) != {"type", "_rpcId", "result"} or reply["type"] != "WorkspacePlanDraftResult"
            or not isinstance(reply["result"], dict)):
        raise service.RegistryError(502, "invalid_plan")
    result = reply["result"]
    if set(result) == {"ok", "code"} and result["ok"] is False:
        errors = {"planner_busy": (429, "planner_busy"), "planner_timeout": (504, "planner_timeout"),
                  "planner_unavailable": (503, "planner_unavailable")}
        code = result["code"]
        raise service.RegistryError(*(errors.get(code, (502, "invalid_plan")) if isinstance(code, str)
                                     else (502, "invalid_plan")))
    if set(result) != {"ok", "tasks"} or result["ok"] is not True:
        raise service.RegistryError(502, "invalid_plan")
    try:
        draft = Draft.model_validate({"tasks": result["tasks"]})
    except ValidationError:
        raise service.RegistryError(502, "invalid_plan") from None
    routes = {(c["nodeId"], c["provider"]) for c in allowed}
    for task in draft.tasks:
        pick = (task.recommendation.nodeId, task.recommendation.provider)
        if pick != (None, None) and pick not in routes:
            raise service.RegistryError(502, "invalid_plan")
    return draft


_busy: set[tuple[str, str]] = set()
_lock = Lock()


@contextmanager
def single_flight(target: Binding):
    # Fail fast rather than queue costly model calls. No goal, draft or history is retained.
    key = (target.tenant, target.node_id)
    with _lock:
        if key in _busy or len(_busy) >= 64:
            raise service.RegistryError(429, "planner_busy")
        _busy.add(key)
    try:
        yield
    finally:
        with _lock:
            _busy.discard(key)
