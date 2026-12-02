from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Literal, Self

from pydantic import AliasGenerator, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic.alias_generators import to_camel

from ..utils.time import aware_utc


RunStatus = Literal["queued", "running", "succeeded", "failed", "canceled"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class TaskInput(_Input):
    key: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    depends_on: list[str] = Field(default_factory=list)
    provider: str | None = Field(default=None, max_length=20)
    isolation: str = Field(default="worktree", min_length=1, max_length=20)
    payload: JsonValue = None


class RunInput(_Input):
    title: str = Field(min_length=1, max_length=200)
    client_run_key: str | None = Field(default=None, max_length=120)
    project_key: str | None = Field(default=None, max_length=120)
    budget: dict[str, JsonValue] | None = None
    default_node_id: str | None = Field(default=None, min_length=1, max_length=36)
    tasks: list[TaskInput]

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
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


class DispatchReport(_Input):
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
