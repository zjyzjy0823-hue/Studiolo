"""Review-only projection of GitHub.com Actions workflow-run observations.

The caller supplies a trusted PR binding and snapshots from a trusted reader.
This module does not authenticate API responses, open URLs, or authorize Git
writes, merges, releases, or scheduling.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

from .schemas import GitSha


Identifier = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
RunState = Literal["requested", "queued", "waiting", "pending", "in_progress", "completed"]
Conclusion = Literal[
    "success", "failure", "cancelled", "timed_out", "action_required", "neutral",
    "skipped", "stale", "startup_failure",
]
Result = Literal["accepted", "duplicate", "stale", "conflict", "unmatched", "invalid"]


def _non_null_sha(value: str) -> str:
    if not value.strip("0"):
        raise ValueError("A null Git object id is not a PR head")
    return value


HeadSha = Annotated[GitSha, AfterValidator(_non_null_sha)]


def _api_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ):
        raise ValueError("Workflow updated_at must be a timestamp with a timezone")
    return datetime.fromisoformat(value).astimezone(timezone.utc)


class PullRequestBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    repository_id: Identifier  # GitHub.com base repository id, not its display name or the fork id.
    pull_request: Identifier
    head_sha: HeadSha


class _GitHubFields(BaseModel):
    # Read only the published fields needed for correlation; no output links,
    # actors, titles, raw payloads, credentials, or unrelated metadata survive.
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


class _Repository(_GitHubFields):
    id: Identifier


class _PRBase(_GitHubFields):
    repo: _Repository


class _PRHead(_GitHubFields):
    sha: HeadSha


class _PRAssociation(_GitHubFields):
    number: Identifier
    base: _PRBase
    head: _PRHead


class _WorkflowRun(_GitHubFields):
    id: Identifier
    run_attempt: Identifier
    workflow_id: Identifier
    repository: _Repository
    head_sha: HeadSha
    event: str
    pull_requests: list[_PRAssociation] = Field(max_length=1000)
    status: RunState
    conclusion: Conclusion | None
    updated_at: Annotated[datetime, BeforeValidator(_api_timestamp)]

    @model_validator(mode="after")
    def _state_and_conclusion_agree(self) -> Self:
        if (self.status == "completed") != (self.conclusion is not None):
            raise ValueError("Only completed workflow runs have a conclusion")
        return self


@dataclass(frozen=True, slots=True)
class WorkflowRunReceipt:
    target: PullRequestBinding
    workflow_id: int
    run_id: int
    run_attempt: int
    status: RunState
    conclusion: Conclusion | None
    updated_at: datetime


class WorkflowRunProjection:
    """One PR and one head per instance; caller owns persistence and concurrency."""

    def __init__(self, target: PullRequestBinding):
        self._target = target
        self._runs: dict[int, WorkflowRunReceipt] = {}

    @property
    def receipts(self) -> tuple[WorkflowRunReceipt, ...]:
        return tuple(self._runs[run_id] for run_id in sorted(self._runs))

    def observe(self, payload: object) -> Result:
        """Return a disposition; only an accepted observation changes displayed facts."""
        try:
            run = _WorkflowRun.model_validate(payload)
        except (ValidationError, OverflowError):
            return "invalid"

        target = self._target
        if run.repository.id != target.repository_id or run.event != "pull_request":
            return "unmatched"
        associated_heads = {
            item.head.sha for item in run.pull_requests
            if item.number == target.pull_request and item.base.repo.id == target.repository_id
        }
        if len(associated_heads) > 1:
            return "conflict"  # Contradictory evidence even inside the same snapshot.
        if not associated_heads:
            return "unmatched"  # Do not fall back to the head branch or infer an unlisted PR.
        if run.head_sha != target.head_sha or associated_heads != {target.head_sha}:
            return "stale"

        receipt = WorkflowRunReceipt(
            target, run.workflow_id, run.id, run.run_attempt, run.status, run.conclusion, run.updated_at,
        )
        previous = self._runs.get(run.id)
        if previous is not None:
            if receipt.workflow_id != previous.workflow_id:
                return "conflict"
            if receipt.run_attempt < previous.run_attempt:
                return "stale"
            if receipt.run_attempt == previous.run_attempt:
                if receipt.updated_at < previous.updated_at:
                    return "stale"
                if (receipt.status, receipt.conclusion) == (previous.status, previous.conclusion):
                    # Advance the observed watermark without a second notification.
                    if receipt.updated_at > previous.updated_at:
                        self._runs[run.id] = receipt
                    return "duplicate"
                if previous.status == "completed":
                    return "conflict" if receipt.status == "completed" else "stale"
                if receipt.updated_at == previous.updated_at and receipt.status != "completed":
                    return "conflict"
                # A completion and the preceding poll can have an equal GitHub
                # timestamp. Only the terminal transition wins that tie.
        self._runs[run.id] = receipt
        return "accepted"
