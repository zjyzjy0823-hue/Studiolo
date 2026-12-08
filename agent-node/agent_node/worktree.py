"""同仓库多 Agent 并发执行的 Git Worktree 沙箱管理器。"""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from .config import PathOutsideAllowedRootsError, ensure_allowed_path


_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"git {' '.join(args)} failed")
    return res.stdout.strip()


def resolve_repo_root(target: str | Path, allowed_roots: tuple[Path, ...]) -> Path:
    safe_target = ensure_allowed_path(target, allowed_roots)
    top = _run_git(safe_target, "rev-parse", "--show-toplevel")
    return ensure_allowed_path(top, allowed_roots)


def project_identity(cwd: Path, allowed_roots: tuple[Path, ...]) -> dict[str, str]:
    try:
        root = resolve_repo_root(cwd, allowed_roots)
    except (RuntimeError, OSError, PathOutsideAllowedRootsError):
        return {}
    project = {"projectName": root.name}
    try:
        remote = _run_git(root, "config", "--local", "--get", "remote.origin.url")
        if "://" in remote:
            url = urlsplit(remote)
            host, path = url.hostname, url.path
        else:
            match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):(.+)", remote)
            if not match or len(match[1]) == 1:  # Windows drive letter
                return project
            host, path = match.groups()
        path = path.strip("/").removesuffix(".git")
        if not host or not path or "/" not in path:
            return project
        normalized = f"{host.lower()}/{path}"
        repo_name = path.rsplit("/", 1)[-1]
        if repo_name and not any(char in repo_name for char in "?#@"):
            project["projectName"] = repo_name
        return {**project, "projectKey": f"git:{sha256(normalized.encode()).hexdigest()}"}
    except (RuntimeError, ValueError, OSError):
        return project


def recover_session_worktree(cwd: Path, allowed_roots: tuple[Path, ...]) -> tuple[Path, Path] | None:
    worktree = next((path for path in (cwd, *cwd.parents) if path.parent.name == ".studiolo-worktrees"), None)
    if worktree is None or not (worktree / ".git").is_file():
        return None
    base = ensure_allowed_path(worktree.parent.parent, allowed_roots)
    base_git = _run_git(base, "rev-parse", "--path-format=absolute", "--git-common-dir")
    worktree_git = _run_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if Path(base_git).resolve() != Path(worktree_git).resolve():
        return None
    return base, worktree


def current_session_ref(cwd: Path) -> str:
    return _run_git(cwd, "branch", "--show-current") or _run_git(cwd, "rev-parse", "--short", "HEAD")


def create_session_worktree(
    repo_path: str | Path,
    session_id: str,
    allowed_roots: tuple[Path, ...],
    *,
    branch_name: str | None = None,
) -> Path:
    """在 allowedRoots 范围内为并发会话创建隔离的 Git Worktree（支持指定分支名或默认分离头）。"""
    repo_root = resolve_repo_root(repo_path, allowed_roots)
    safe_id = _SAFE_ID_RE.sub("-", session_id).strip("-") or "session"
    worktree_dir = repo_root / ".studiolo-worktrees" / safe_id
    # 先校验 worktree 目标路径本身不逃出 allowedRoots
    ensure_allowed_path(worktree_dir, allowed_roots)
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if (worktree_dir / ".git").exists():
        return Path(os.path.realpath(worktree_dir))
    clean_branch = _SAFE_ID_RE.sub("-", str(branch_name or "").strip()).strip("-.")
    if clean_branch:
        try:
            _run_git(repo_root, "worktree", "add", "-b", clean_branch, str(worktree_dir))
        except RuntimeError:
            _run_git(repo_root, "worktree", "add", "--detach", str(worktree_dir))
    else:
        _run_git(repo_root, "worktree", "add", "--detach", str(worktree_dir))
    return ensure_allowed_path(worktree_dir, allowed_roots)


@dataclass(frozen=True)
class OrchCheckout:
    worktree_id: str
    path: Path
    cwd: Path
    base_sha: str

    def receipt(self) -> dict[str, str]:
        return {
            "worktreeId": self.worktree_id, "worktreePath": str(self.path),
            "cwd": str(self.cwd), "baseSha": self.base_sha,
        }


ORCH_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")


def _orch_git(cwd: Path, *args: str) -> str:
    # Never inherit a launcher's repo/index redirect (e.g. Node launched from
    # within a Git hook). Git config and tool permissions are not OS isolation.
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
               "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH",
               "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_PREFIX", "GIT_NAMESPACE"}
    env = {key: value for key, value in os.environ.items() if key.upper() not in blocked}
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "core.fsmonitor=false",
         "-c", "submodule.recurse=false", "--no-replace-objects", *args],
        capture_output=True, text=True, timeout=24, env=env,
    )
    if result.returncode:
        raise RuntimeError("Git could not prepare the requested isolated worktree")
    return result.stdout.strip()


def create_orch_worktree(
    cwd: str, dispatch_id: str, scope: str, base_sha: str | None, allowed_roots: tuple[Path, ...],
    *, on_plan: Callable[[OrchCheckout], None],
) -> OrchCheckout:
    """Create a pinned linked worktree without changing the source checkout or Git hooks."""
    safe_cwd = ensure_allowed_path(cwd, allowed_roots)
    if not Path(cwd).is_absolute() or not safe_cwd.is_dir():
        raise ValueError("An existing absolute repository directory is required")
    repo = ensure_allowed_path(_orch_git(safe_cwd, "rev-parse", "--show-toplevel"), allowed_roots)
    common = ensure_allowed_path(
        _orch_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"), allowed_roots,
    )
    if base_sha is not None and not ORCH_SHA.fullmatch(base_sha):
        raise ValueError("A complete Git object ID is required")
    commit = _orch_git(repo, "rev-parse", "--verify", f"{base_sha or 'HEAD'}^{{commit}}")
    if (not ORCH_SHA.fullmatch(commit) or (base_sha is not None and commit != base_sha.lower())):
        raise ValueError("Base SHA must identify a commit")
    # Git administration data is already ignored. No edit to .gitignore,
    # original index, or source working files is needed, even with a root
    # allowlist containing only this repository.
    container = common / "studiolo-orch"
    if ensure_allowed_path(container, allowed_roots) != container:
        raise ValueError("Worktree container cannot be a redirect")
    container.mkdir(exist_ok=True)
    workspace = container / sha256(f"{scope}:{dispatch_id}".encode()).hexdigest()[:32]
    if ensure_allowed_path(workspace, allowed_roots) != workspace or workspace.exists() or workspace.is_symlink():
        raise ValueError("Worktree already present; preserving it for recovery")
    # Use a real empty hooks directory on both Windows and POSIX.
    on_plan(OrchCheckout(dispatch_id, workspace, workspace / safe_cwd.relative_to(repo), commit))
    with tempfile.TemporaryDirectory(prefix="hooks-", dir=container) as no_hooks:
        _orch_git(repo, "-c", f"core.hooksPath={no_hooks}",
                  "worktree", "add", "--detach", "--", str(workspace), commit)
    actual = ensure_allowed_path(workspace / safe_cwd.relative_to(repo), allowed_roots)
    if (not actual.is_dir() or not actual.is_relative_to(workspace)
            or not (workspace / ".git").is_file()
            or ensure_allowed_path(_orch_git(actual, "rev-parse", "--show-toplevel"), allowed_roots) != workspace
            or _orch_git(actual, "rev-parse", "--verify", "HEAD") != commit):
        raise ValueError("Git did not return the requested working directory and base")
    return OrchCheckout(dispatch_id, workspace, actual, commit)


def remove_session_worktree(repo_path: str | Path, worktree_path: str | Path, allowed_roots: tuple[Path, ...]) -> None:
    repo_root = resolve_repo_root(repo_path, allowed_roots)
    safe_wt = ensure_allowed_path(worktree_path, allowed_roots)
    expected_parent = Path(os.path.realpath(repo_root / ".studiolo-worktrees"))
    if safe_wt.parent != expected_parent and (
        os.name != "nt" or str(safe_wt.parent).lower() != str(expected_parent).lower()
    ):
        raise PathOutsideAllowedRootsError("Refusing to remove directory outside .studiolo-worktrees")
    _run_git(repo_root, "worktree", "remove", "--force", str(safe_wt))
