"""Run the impact plan locally and report verified results; never publish a release."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import re

from change_impact import ROOT, arguments, git, human, plan
from verify_release_candidate import SCOPE as CANDIDATE_SCOPE, verify as verify_candidate


def fingerprint(result):
    digest = hashlib.sha256(json.dumps(json.loads((ROOT / ".validation-baseline.json").read_text()), sort_keys=True).encode())
    for path in result["changedFiles"]:
        digest.update(path.encode("utf-8", errors="surrogateescape"))
        if result["includesWorktree"]:
            file = ROOT / path
            # Git's clean filters normalize Windows line endings just as commit does.
            blob = git("hash-object", "--path", path, path, root=ROOT).strip() if file.is_file() else "DELETED"
        else:
            try:
                blob = git("rev-parse", "--verify", f'{result["head"]}:{path}', root=ROOT).strip()
            except ValueError:
                blob = "DELETED"
        digest.update(blob.encode())
    return digest.hexdigest()


def commands(result):
    required = result["requiredValidation"]
    selected = {}
    if "tooling-targeted" in required:
        selected["tooling-targeted"] = [(ROOT, [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_validation_tooling.py"])]
    if "frontend-targeted" in required:
        selected["frontend-targeted"] = [(ROOT, ["node", "--test", "tests/diagnostics.test.mjs", "tests/automation.test.mjs", "tests/core-sync.test.mjs"])]
    if "frontend-build" in required:
        selected["frontend-build"] = [(ROOT, ["node", "node_modules/vue-tsc/bin/vue-tsc.js", "--noEmit"]),
                                      (ROOT, ["node", "node_modules/vite/bin/vite.js", "build"]),
                                      (ROOT, ["node", "node_modules/vite/bin/vite.js", "build", "--mode", "desktop"])]
    if "backend-targeted" in required:
        # Map ordinary services to existing tests; diagnostics touches Settings and health metadata.
        tests = {"tests/test_diagnostics.py", "tests/test_settings.py", "tests/test_desktop.py"}
        for path in result["changedFiles"]:
            if path.startswith("backend/tests/test_") and path.endswith(".py"):
                tests.add(path.removeprefix("backend/"))
            if path.startswith("backend/app/"):
                for name in ("ledger", "data", "websites", "automation", "agents", "devices", "dashboard"):
                    if name in path:
                        candidate = ROOT / "backend/tests" / f"test_{name if name != 'websites' else 'api'}.py"
                        if candidate.exists():
                            tests.add("tests/" + candidate.name)
        selected["backend-targeted"] = [(ROOT / "backend", [sys.executable, "-m", "pytest", "-q", *sorted(tests)])]
    if "integration-tests" in required:
        selected["integration-tests"] = [(ROOT / "backend", [sys.executable, "-m", "pytest", "-q", "tests/test_background_sync_integration.py", "tests/test_conflicts.py", "tests/test_core_connection_hardening.py", "tests/test_migrations.py"])]
    if "device-client-targeted" in required:
        selected["device-client-targeted"] = [(ROOT, [sys.executable, "-m", "pytest", "-q", "device-client/tests"])]
    if "openclaw-targeted" in required:
        selected["openclaw-targeted"] = [(ROOT / "agent-adapters/openclaw", [sys.executable, "-m", "pytest", "-q"])]
    return selected


def required_jobs_for(workflow_text, is_tag_run):
    jobs_section = re.search(r"^jobs:[^\n]*\n(.*?)(?=^[\w-]+:|\Z)", workflow_text, re.M | re.S)
    job_blocks = re.split(r"^  ([\w-]+):", jobs_section[1] if jobs_section else "", flags=re.M)
    required_jobs = set()
    for name, block in zip(job_blocks[1::2], job_blocks[2::2]):
        job_if = re.search(r"^    if:(.*)$", block, re.M)
        condition = job_if[1] if job_if else ""
        if not is_tag_run and "refs/tags/" in condition and not any(
            marker in condition for marker in ("refs/heads/", "workflow_dispatch")
        ):
            continue
        required_jobs.add(name)
    return required_jobs


def ci_status(run_id, head):
    if not run_id:
        return {"status": "NOT_RUN", "runId": None, "url": None}
    response = subprocess.run(["gh", "run", "view", run_id, "--json", "headSha,headBranch,workflowName,status,conclusion,url,jobs"], cwd=ROOT, capture_output=True, text=True)
    if response.returncode:
        raise ValueError("Unable to verify GitHub CI run")
    run = json.loads(response.stdout)
    if run["headSha"] != head:
        raise ValueError("CI run belongs to a different commit")
    if run["workflowName"] != "CI":
        raise ValueError("Run is not the repository CI workflow")
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    is_tag_run = re.match(r"^v\d", run["headBranch"] or "") is not None
    required_jobs = required_jobs_for(workflow, is_tag_run)
    # A matrix job surfaces as "<job> (<values>)" in the run payload; match on the base job name.
    job_results = [(job["name"].split(" (", 1)[0].strip(), job["conclusion"]) for job in run["jobs"]]
    completed_jobs = {name for name, conclusion in job_results if conclusion == "success"}
    passed = (
        bool(required_jobs)
        and required_jobs <= completed_jobs
        and run["conclusion"] == "success"
        and all(conclusion == "success" for name, conclusion in job_results
                if name in required_jobs or conclusion != "skipped")
    )
    return {"status": "PASS" if passed else "PENDING" if run["status"] != "completed" else "FAIL", "runId": run_id, "url": run["url"]}


def release_gate(local, ci, clean, candidate):
    code_ready = clean and ci["status"] == "PASS" and all(value == "PASS" for value in local.values())
    return {"sourceValidationReady": code_ready,
            "releaseReadyScope": CANDIDATE_SCOPE if candidate is not None else "source-validation-only",
            "releaseCandidate": candidate if candidate is not None else {"status": "NOT_RUN"},
            "releaseReady": code_ready and (candidate is None or candidate["status"] == "PASS")}


def main():
    parser = arguments(__doc__)
    parser.add_argument("--run-local", action="store_true", help="execute supported required checks; physical/smoke checks remain NOT_RUN")
    parser.add_argument("--evidence", type=Path, help="save or reuse command results for the same tree (local trusted evidence)")
    parser.add_argument("--ci-run", help="verify this exact HEAD against a GitHub Actions run")
    parser.add_argument("--staged-release", type=Path, help="also require an offline Windows+Android candidate check (docs/release-candidate-preflight.md)")
    parser.add_argument("--asset-base-url", help="expected staged asset location; not fetched")
    parser.add_argument("--android-asset-base-url", help="alternate expected Android asset location; not fetched")
    args = parser.parse_args()
    if bool(args.staged_release) != bool(args.asset_base_url) or (args.android_asset_base_url is not None and not args.staged_release):
        parser.error("--staged-release and --asset-base-url must be provided together")
    # Release reports always cover all changes from the physical validation baseline.
    args.base = json.loads((ROOT / ".validation-baseline.json").read_text())["baselineCommit"]
    result = plan(args)
    if args.run_local and (not result["includesWorktree"] or result["head"] != git("rev-parse", "HEAD").strip()):
        raise ValueError("--run-local requires --head HEAD --include-worktree")
    tree = fingerprint(result)
    checks = {}
    if args.run_local:
        for name, entries in commands(result).items():
            checks[name] = "PASS"
            for cwd, command in entries:
                print(f"Running {name}: {' '.join(command)}", file=sys.stderr)
                completed = subprocess.run(command, cwd=cwd, stdout=sys.stderr, stderr=sys.stderr)
                if completed.returncode:
                    checks[name] = "FAIL"
                    break
        if args.evidence:
            if fingerprint(plan(args)) != tree:
                raise ValueError("Working tree changed during validation; evidence was not saved")
            args.evidence.write_text(json.dumps({"fingerprint": tree, "testedHead": result["head"], "checks": checks}, indent=2), encoding="utf-8")
    elif args.evidence:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        if evidence["fingerprint"] != tree:
            raise ValueError("Validation evidence is stale for the current tree")
        checks = evidence["checks"]
    ci = ci_status(args.ci_run, result["head"])
    local = {name: checks.get(name, "NOT_RUN") for name in result["requiredValidation"] if name != "github-ci"}
    clean = not bool(git("status", "--porcelain").strip())
    # A historical --head must use that commit's version, not the current checkout's.
    metadata = ((ROOT / "package.json").read_text(encoding="utf-8") if result["includesWorktree"]
                else git("show", f'{result["head"]}:package.json'))
    version = json.loads(metadata)["version"]
    # Cached source validation evidence is never used as package / channel evidence.
    candidate = (verify_candidate(args.staged_release, version, args.asset_base_url, args.android_asset_base_url)
                 if args.staged_release else None)
    gate = release_gate(local, ci, clean, candidate)
    result.update(version=version, localValidation=local, ci=ci, worktreeClean=clean, **gate)
    candidate_text = ""
    if candidate is not None:
        if "reason" in candidate:
            candidate_text += "\nCANDIDATE_REASON=" + candidate["reason"]
        for platform in ("windows", "android"):
            item = candidate[platform]
            candidate_text += f'\nCANDIDATE_{platform.upper()}={item["status"]}' + (": " + item["reason"] if "reason" in item else "")
    print(json.dumps(result, indent=2) if args.json else human(result, "STUDIOLO_VALIDATION_REPORT") +
          f'\nVERSION={version}\n' + "\n".join(f"{name.upper().replace('-', '_')}={status}" for name, status in local.items()) +
          f'\nCI={ci["status"]}\nWORKTREE_CLEAN={"YES" if clean else "NO"}' +
          f'\nRELEASE_READY_SCOPE={gate["releaseReadyScope"]}\nCANDIDATE={gate["releaseCandidate"]["status"]}{candidate_text}' +
          f'\nRELEASE_READY={"YES" if gate["releaseReady"] else "NO"}')
    return 1 if "FAIL" in local.values() or ci["status"] == "FAIL" or (candidate is not None and candidate["status"] != "PASS") else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"Release validation failed: {error}", file=sys.stderr)
        sys.exit(1)
