from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from graphlib import CycleError, TopologicalSorter
from typing import Literal, Self
from uuid import UUID

from pydantic import AliasGenerator, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic.alias_generators import to_camel

from ..utils.time import aware_utc


SHA_PATTERN = r"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$"
Isolation = Literal["shared", "worktree"]


RunStatus = Literal["queued", "running", "succeeded", "failed", "canceled"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class TaskInput(_Input):
    key: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    depends_on: list[str] = Field(default_factory=list)
    provider: str | None = Field(default=None, max_length=20)
    isolation: Isolation = "worktree"
    base_sha: str | None = Field(default=None, pattern=SHA_PATTERN)
    payload: JsonValue = None
    dev_workspace_id: UUID | None = None
    workspace_generation: int | None = Field(default=None, strict=True, gt=0, le=2**31 - 1)

    action_node_id: UUID | None = None
    graph_revision: int | None = Field(default=None, strict=True, ge=1, le=2**31-1)

    @model_validator(mode="after")
    def validate_base(self) -> Self:
        if (self.dev_workspace_id is None) != (self.workspace_generation is None):
            raise ValueError("devWorkspaceId and workspaceGeneration are required together")
        if (self.action_node_id is None) != (self.graph_revision is None):
            raise ValueError("actionNodeId and graphRevision are required together")
        if self.action_node_id is not None and self.dev_workspace_id is None:
            raise ValueError("An action node requires a registered workspace")
        if self.dev_workspace_id is not None and self.isolation != "worktree":
            raise ValueError("Registered workspace requires worktree isolation")
        if self.base_sha is not None:
            if self.isolation != "worktree":
                raise ValueError("baseSha requires worktree isolation")
            self.base_sha = self.base_sha.lower()
        return self


class RunInput(_Input):
    title: str = Field(min_length=1, max_length=200)
    client_run_key: str | None = Field(default=None, max_length=120)
    project_key: str | None = Field(default=None, max_length=120)
    budget: dict[str, JsonValue] | None = None
    default_node_id: str | None = Field(default=None, min_length=1, max_length=36)
    tasks: list[TaskInput]

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        if any(task.action_node_id for task in self.tasks) and (
                len(self.tasks) != 1 or not self.client_run_key or self.tasks[0].depends_on):
            raise ValueError("Confirm one independent graph node with a clientRunKey")
        graph = {task.key: task.depends_on for task in self.tasks}
        if len(graph) != len(self.tasks):
            raise ValueError("Task keys must be unique")
        for key, dependencies in graph.items():
            for dependency in dependencies:
                if dependency not in graph:
                    raise ValueError(f"Task {key!r} depends on unknown task {dependency!r}")
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise ValueError("Task dependencies contain a cycle") from exc
        return self


class GateDecision(_Input):
    decision: Literal["approve", "deny"]
    note: str | None = Field(default=None, max_length=500)


class DispatchUsage(_Input):
    input_tokens: int = Field(alias="in", ge=0)
    output_tokens: int = Field(alias="out", ge=0)


class _FencedOperation(_Input):
    operation_id: str | None = Field(default=None, min_length=1, max_length=36)
    delivery_fence: int | None = Field(default=None, strict=True, gt=0, le=2**31 - 1)

    @model_validator(mode="after")
    def paired_fence(self) -> Self:
        if (self.operation_id is None) != (self.delivery_fence is None):
            raise ValueError("operationId and deliveryFence are required together")
        return self


class DispatchStart(_FencedOperation):
    session_id: str = Field(min_length=1, max_length=255)


class WorktreeReceipt(_Input):
    cwd: str = Field(min_length=1, max_length=4096)
    worktree_path: str = Field(min_length=1, max_length=4096)
    worktree_id: str = Field(min_length=1, max_length=64)
    base_sha: str = Field(pattern=SHA_PATTERN)

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        path = PurePosixPath if self.worktree_path.startswith("/") else PureWindowsPath
        checkout, cwd = path(self.worktree_path), path(self.cwd)
        if (not checkout.is_absolute() or not cwd.is_absolute() or not cwd.is_relative_to(checkout)
                or ".." in cwd.parts or ".." in checkout.parts or "\x00" in self.cwd + self.worktree_path):
            raise ValueError("The working directory must be inside the worktree")
        self.base_sha = self.base_sha.lower()
        return self


class DispatchReport(_FencedOperation):
    state: Literal["succeeded", "failed"]
    session_id: str = Field(min_length=1, max_length=255)
    turn_id: str | None = None
    summary: str
    error_code: str | None = Field(default=None, max_length=64)
    usage: DispatchUsage | None = None


class _Output(BaseModel):
    model_config = ConfigDict(from_attributes=True, alias_generator=AliasGenerator(serialization_alias=to_camel))


class _Record(_Output):
    id: str
    workspace_id: str
    created_at: datetime
    updated_at: datetime

    @field_validator(
        "created_at", "updated_at", "finished_at", "lease_expires_at", "started_at", "ended_at", "expires_at",
        "decided_at", check_fields=False,
    )
    @classmethod
    def utc_timestamp(cls, value: datetime | None) -> datetime | None:
        return aware_utc(value)


class RunOut(_Record):
    initiator_user_id: int
    title: str
    client_run_key: str | None
    project_key: str | None
    status: RunStatus
    budget: dict | None = Field(validation_alias="budget_json")
    summary: dict | None = Field(validation_alias="summary_json")
    result: dict | None = Field(validation_alias="result_json")
    finished_at: datetime | None


class DispatchOut(_Record):
    run_id: str
    task_id: str
    attempt: int
    node_id: str
    provider: str
    session_id: str | None
    worktree_id: str | None
    operation_id: str | None = None
    delivery_fence: int | None = None
    delivery_state: str | None = None
    delivery_error_code: str | None = None
    checkout_id: str | None = None
    cwd: str | None
    worktree_path: str | None
    base_sha: str | None
    status: str
    lease_expires_at: datetime | None
    started_at: datetime | None
    ended_at: datetime | None
    error_code: str | None
    result: dict | None = Field(validation_alias="result_json")


class TaskOut(_Record):
    run_id: str
    key: str = Field(validation_alias="task_key")
    title: str
    depends_on: list[str] = Field(validation_alias="depends_on_json")
    provider: str | None
    isolation: str
    base_sha: str | None
    dev_workspace_id: str | None
    workspace_generation: int | None
    status: str
    max_attempts: int
    attempts: int
    payload: JsonValue = Field(validation_alias="payload_json")
    result: dict | None = Field(validation_alias="result_json")
    error_code: str | None
    session_id: str | None
    finished_at: datetime | None
    dispatches: list[DispatchOut] = Field(default_factory=list)


class GateOut(_Record):
    run_id: str
    task_id: str | None
    kind: str
    risk: str
    summary: str
    payload: JsonValue = Field(validation_alias="payload_json")
    status: str
    decision_by: int | None
    decision_note: str | None
    expires_at: datetime | None
    decided_at: datetime | None
    result: dict | None = Field(validation_alias="result_json")


class RunList(_Output):
    items: list[RunOut]
    next_cursor: str | None


class RunTree(_Output):
    run: RunOut
    tasks: list[TaskOut]
    gates: list[GateOut]


class CancelRunResult(_Output):
    run: RunOut
    changed: bool


class RetryResult(_Output):
    changed: bool
    run_id: str
    task_ids: list[str]


class QuestionRef(_Input):
    request_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")


class WorkerQuestionProof(QuestionRef):
    delivery_fence: int = Field(strict=True, gt=0, le=2**31 - 1)
    session_id: str = Field(min_length=1, max_length=255)


class WorkerAsk(WorkerQuestionProof):
    question: str = Field(min_length=1, max_length=500, pattern=r"\S")


class WorkerAnswer(QuestionRef):
    dispatch_id: UUID
    answer: str = Field(min_length=1, max_length=500, pattern=r"\S")
