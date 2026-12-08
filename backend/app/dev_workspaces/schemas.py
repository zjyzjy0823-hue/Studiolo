from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

from ..fleet.execution_hosts import RouteProvider, RouteState
from ..utils.time import aware_utc


CheckoutState = Literal["reserved", "ready", "blocked", "missing"]
WorkspaceStatus = Literal["active", "archived"]
Generation = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


def _git_ref(value: str) -> str:
    if ".." in value or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in value.split("/")):
        raise ValueError("Invalid Git reference")
    return value


GitRef = Annotated[str, StringConstraints(
    min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$",
), AfterValidator(_git_ref)]
GitSha = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$"), AfterValidator(str.lower)]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
PathEvidence = Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class ProjectInput(_Input):
    repo_key: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    name: DisplayName
    default_base_ref: GitRef | None = None
    allowed_node_ids: list[UUID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def canonical_node_policy(self) -> Self:
        self.allowed_node_ids = sorted(set(self.allowed_node_ids))
        return self


class _Intent(_Input):
    desired_node_id: UUID
    desired_base_ref: GitRef | None = None
    desired_base_sha: GitSha | None = None


class WorkspaceInput(_Intent):
    project_id: UUID
    client_key: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    name: DisplayName
    path_policy: Literal["worktree"] = "worktree"


class ArchiveInput(_Input):
    expected_generation: Generation


class RenewInput(_Intent):
    expected_generation: Generation


def receipt_path_fingerprint(worktree_path: str, cwd: str) -> str:
    """Lexical receipt identity, never used to resolve or authorize a host file."""
    from hashlib import sha256

    if any(ord(char) < 32 or ord(char) == 127 for char in worktree_path + cwd):
        raise ValueError("Invalid path in checkout observation")
    windows_path = PureWindowsPath(worktree_path)
    windows = bool(windows_path.drive)
    flavor = PureWindowsPath if windows else PurePosixPath
    checkout_path, cwd_path = flavor(worktree_path), flavor(cwd)
    if (not checkout_path.is_absolute() or not cwd_path.is_absolute() or not checkout_path.name
            or ".." in checkout_path.parts or ".." in cwd_path.parts or not cwd_path.is_relative_to(checkout_path)):
        raise ValueError("Checkout and cwd must be absolute, with cwd inside the checkout")
    canonical = checkout_path.as_posix().casefold() if windows else "/" + str(checkout_path).lstrip("/")
    return sha256(canonical.encode()).hexdigest()


class CheckoutObservation(_Input):
    workspace_generation: Generation
    observation_seq: int = Field(strict=True, ge=1, le=9_223_372_036_854_775_807)
    state: Literal["ready", "blocked", "missing"]
    worktree_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
    worktree_path: PathEvidence | None = None
    cwd: PathEvidence | None = None
    base_sha: GitSha | None = None
    head_sha: GitSha | None = None
    dirty: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        identity = (self.worktree_id, self.worktree_path, self.cwd, self.base_sha)
        if self.state == "ready":
            if any(part is None for part in identity):
                raise ValueError("Ready checkout requires worktreeId, worktreePath, cwd and baseSha")
            receipt_path_fingerprint(self.worktree_path, self.cwd)
        elif any(part is not None for part in (*identity, self.head_sha, self.dirty)):
            raise ValueError("Only ready observations may carry path or Git evidence")
        return self


class _Output(BaseModel):
    model_config = ConfigDict(from_attributes=True, alias_generator=to_camel, populate_by_name=True)


class _Record(_Output):
    id: UUID
    workspace_id: UUID
    created_at: Annotated[datetime, AfterValidator(aware_utc)]


class ProjectOut(_Record):
    repo_key: str
    name: str
    default_base_ref: str | None
    allowed_node_ids: list[UUID]


class LatestRunSummary(_Output):
    run_id: UUID
    stage: str
    active_node_count: int
    total_node_count: int
    updated_at: Annotated[datetime, AfterValidator(aware_utc)]


class WorkspaceOut(_Record):
    latest_run_summary: LatestRunSummary | None = None
    project_id: UUID
    client_key: str
    name: str
    path_policy: Literal["worktree"]
    generation: Generation
    desired_node_id: UUID
    desired_base_ref: str | None
    desired_base_sha: str | None
    status: WorkspaceStatus
    updated_at: Annotated[datetime, AfterValidator(aware_utc)]
    archived_at: Annotated[datetime, AfterValidator(aware_utc)] | None


class CheckoutOut(_Record):
    dev_workspace_id: UUID
    workspace_generation: Generation
    dispatch_id: UUID
    node_id: UUID
    desired_base_ref: str | None
    desired_base_sha: str | None
    state: CheckoutState
    observation_seq: int
    worktree_id: str | None
    worktree_path: str | None
    cwd: str | None
    base_sha: str | None
    head_sha: str | None
    dirty: bool | None
    observed_at: Annotated[datetime, AfterValidator(aware_utc)] | None
    is_current: bool = False


class ProjectList(_Output):
    items: list[ProjectOut]
    next_cursor: UUID | None


class WorkspaceList(_Output):
    items: list[WorkspaceOut]
    next_cursor: UUID | None


class CheckoutList(_Output):
    items: list[CheckoutOut]
    next_cursor: UUID | None

class ExecutionHostOut(_Output):
    driver: Literal["registered_node"] = "registered_node"
    node_id: UUID
    name: str
    platform: str
    provider: RouteProvider
    state: RouteState
    missing_capabilities: list[str]


class ExecutionHostList(_Output):
    items: list[ExecutionHostOut]
    next_cursor: UUID | None
