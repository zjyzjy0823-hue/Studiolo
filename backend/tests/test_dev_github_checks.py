from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from app.dev_workspaces.github_checks import PullRequestBinding, WorkflowRunProjection


BASE = 123
FORK = 987
PR = 42
HEAD = "a" * 40
OLD = "b" * 40
WHEN = "2026-12-07T14:00:00Z"
LATER = "2026-12-07T14:01:00Z"
ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts/project-pr-checks.py"


def association(head=HEAD, *, repository=BASE, pr=PR):
    return {
        "number": pr,
        "base": {"repo": {"id": repository}, "sha": "9" * 40},
        "head": {"repo": {"id": FORK}, "sha": head, "ref": "test-branch"},
    }


def run(head=HEAD, **changes):
    return {
        "id": 4500,
        "workflow_id": 15,
        "run_attempt": 1,
        "event": "pull_request",
        "repository": {"id": BASE, "full_name": "example/test"},
        "head_repository": {"id": FORK},
        "head_branch": "test-branch",
        "head_sha": head,
        "pull_requests": [association(head)],
        "status": "completed",
        "conclusion": "success",
        "updated_at": WHEN,
        **changes,
    }


def projection(head=HEAD):
    return WorkflowRunProjection(PullRequestBinding(repository_id=BASE, pull_request=PR, head_sha=head))


@pytest.mark.parametrize(("payload", "disposition"), [
    (run(repository={"id": FORK, "full_name": "example/test"}), "unmatched"),
    (run(pull_requests=[association(repository=FORK)]), "unmatched"),
    (run(pull_requests=[association(pr=PR + 1)]), "unmatched"),  # Same commit, different PR.
    (run(pull_requests=[]), "unmatched"),
    (run(event="pull_request_target"), "unmatched"),
    (run(event="push"), "unmatched"),
    (run(OLD), "stale"),
    (run(OLD, pull_requests=[association()]), "stale"),
    (run(pull_requests=[association(OLD)]), "stale"),
    (run(pull_requests=[association(), association(OLD)]), "conflict"),
])
def test_scope_is_base_repository_pull_number_and_exact_head(payload, disposition):
    checks = projection()
    assert checks.observe(payload) == disposition
    assert checks.receipts == ()
    # Neither an unlisted fork nor a misleading payload name can select scope.
    assert checks.observe(run(repository={"id": BASE, "full_name": "example/renamed"},
                              pull_requests=[association(pr=PR - 1), association()])) == "accepted"
    assert checks.receipts[0].target.head_sha == HEAD


def test_duplicate_has_no_second_receipt_and_newer_watermark_fences_late_poll():
    checks = projection(head=HEAD.upper())
    assert checks.observe(run(status="queued", conclusion=None)) == "accepted"
    assert checks.observe(run(HEAD.upper(), status="queued", conclusion=None,
                              updated_at="2026-12-07T15:00:00+01:00")) == "duplicate"
    assert checks.observe(run(status="queued", conclusion=None, updated_at=LATER)) == "duplicate"
    assert checks.observe(run(status="in_progress", conclusion=None)) == "stale"
    assert len(checks.receipts) == 1
    assert checks.receipts[0].updated_at == datetime(2026, 12, 7, 14, 1, tzinfo=timezone.utc)


def test_completion_wins_same_second_then_a_same_attempt_cannot_reopen():
    checks = projection()
    pending = run(status="in_progress", conclusion=None)
    cancelled = run(conclusion="cancelled")
    assert checks.observe(pending) == "accepted"
    assert checks.observe(cancelled) == "accepted"
    assert checks.observe(cancelled) == "duplicate"
    assert checks.observe(pending) == "stale"
    assert checks.observe(dict(pending, updated_at=LATER)) == "stale"
    assert checks.observe(run(conclusion="success", updated_at=LATER)) == "conflict"
    assert checks.receipts[0].conclusion == "cancelled"


def test_higher_attempt_replaces_result_and_old_cancellation_cannot_affect_it():
    checks = projection()
    assert checks.observe(run(conclusion="failure")) == "accepted"
    assert checks.observe(run(run_attempt=2, status="queued", conclusion=None)) == "accepted"
    assert checks.observe(run(workflow_id=16, run_attempt=2, conclusion="success")) == "conflict"
    assert checks.observe(run(conclusion="cancelled", updated_at=LATER)) == "stale"
    assert checks.receipts[0].run_attempt == 2
    assert checks.receipts[0].conclusion is None
    assert checks.observe(run(run_attempt=2, updated_at=LATER)) == "accepted"
    assert checks.receipts[0].conclusion == "success"


def test_new_workflow_run_ids_do_not_replace_previous_runs_or_conflicting_polls():
    checks = projection()
    assert checks.observe(run(id=4800, status="in_progress", conclusion=None)) == "accepted"
    assert checks.observe(run(id=4800, status="queued", conclusion=None)) == "conflict"
    assert checks.observe(run(id=4200, conclusion="skipped")) == "accepted"
    assert [(row.run_id, row.conclusion) for row in checks.receipts] == [(4200, "skipped"), (4800, None)]


@pytest.mark.parametrize("changes", [
    {"id": True},
    {"run_attempt": "2"},
    {"run_attempt": 0},
    {"workflow_id": 2**63},
    {"head_sha": HEAD[:8]},
    {"head_sha": HEAD + "\n"},
    {"head_sha": "0" * 40},
    {"repository": {"full_name": "example/test"}},
    {"pull_requests": None},
    {"conclusion": None},
    {"conclusion": "SUCCESS"},
    {"status": "in_progress", "conclusion": "success"},
    {"updated_at": 1_800_000_000},
    {"updated_at": "2026-12-07T14:00:00"},
    {"updated_at": "2026-13-07T14:00:00Z"},
    {"updated_at": "2026-12-07T14:00:00+00:60"},
])
def test_malformed_rows_do_not_produce_evidence(changes):
    checks = projection()
    assert checks.observe(run(**changes)) == "invalid"
    assert checks.receipts == ()


def cli(file, head=HEAD):
    return subprocess.run(
        [sys.executable, str(CLI), "--repository-id", str(BASE), "--pr", str(PR), "--head", head, str(file)],
        capture_output=True, text=True, timeout=10,
    )


def test_cli_uses_two_real_local_git_shas_but_only_fixture_ci(tmp_path):
    def git(*args):
        result = subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True,
                                timeout=10, check=True)
        return result.stdout.strip()

    git("init", "--quiet")
    git("-c", "user.email=test@example.invalid", "-c", "user.name=Test",
        "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "first")
    first_head = git("rev-parse", "HEAD")
    git("-c", "user.email=test@example.invalid", "-c", "user.name=Test",
        "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "second")
    current_head = git("rev-parse", "HEAD")
    assert first_head != current_head

    fresh = run(current_head, run_attempt=2, conclusion="cancelled", html_url="https://example.invalid",
                actor={"token": "fixture-token-must-not-echo"})
    file = tmp_path / "workflow-runs.json"
    file.write_text(json.dumps({"total_count": 5, "workflow_runs": [
        fresh, run(first_head, id=4600, updated_at=LATER),
        run(current_head, updated_at=LATER), fresh,
        run(current_head, pull_requests=[association(current_head, pr=PR + 1)]),
    ]}), encoding="utf-8")

    outcome = cli(file, current_head)
    assert outcome.returncode == 0, outcome.stderr
    report = json.loads(outcome.stdout)
    assert report["review_only"] is True and report["ambiguous"] is False
    assert report["binding"] == {"repository_id": BASE, "pull_request": PR, "head_sha": current_head}
    assert report["dispositions"] == ["accepted", "stale", "stale", "duplicate", "unmatched"]
    assert [(r["run_id"], r["run_attempt"], r["conclusion"]) for r in report["receipts"]] == [(4500, 2, "cancelled")]
    assert "fixture-token-must-not-echo" not in outcome.stdout
    assert "https://example.invalid" not in outcome.stdout
    assert git("rev-parse", "HEAD") == current_head
    assert git("status", "--porcelain", "--untracked-files=no") == ""


def test_cli_reports_conflicts_without_replacing_previous_observation(tmp_path):
    file = tmp_path / "snapshots.json"
    file.write_text(json.dumps([run(conclusion="failure"), run(conclusion="success", updated_at=LATER)]),
                    encoding="utf-8")
    result = cli(file)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["ambiguous"] is True
    assert report["dispositions"] == ["accepted", "conflict"]
    assert report["receipts"][0]["conclusion"] == "failure"


@pytest.mark.parametrize("content", [
    b'{"workflow_runs":[],"workflow_runs":[]}',
    b"[NaN]",
    b"[" * 2000 + b"]" * 2000,
    b" " * (4 * 1024 * 1024 + 1),
], ids=["duplicate-json-key", "non-json-value", "nested-array-not-a-run", "over-4-mib"])
def test_cli_rejects_ambiguous_or_unbounded_input(tmp_path, content):
    file = tmp_path / "snapshots.json"
    file.write_bytes(content)
    result = cli(file)
    assert result.returncode == 2
    assert not result.stdout
