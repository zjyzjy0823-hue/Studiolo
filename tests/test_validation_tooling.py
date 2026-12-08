import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from change_impact import analyze, classify, plan
from verify_release_candidate import verify as verify_candidate

spec = importlib.util.spec_from_file_location("release", ROOT / "scripts/validate-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
BASELINE = json.loads((ROOT / ".validation-baseline.json").read_text())


def ci_run(head_branch):
    # Matrix jobs are reported as "<job> (<values>)" — the gate compares base names.
    jobs = (
        "frontend", "backend", "backend-postgres", "device-client", "openclaw-adapter",
        "agent-node-and-edge", "desktop-windows", "desktop-macos (macos-15-intel, x64)",
        "desktop-macos (macos-latest, aarch64)", "validation-impact", "contracts",
    )
    return {
        "headSha": "current", "headBranch": head_branch, "workflowName": "CI",
        "status": "completed", "conclusion": "success", "url": "https://example.invalid",
        "jobs": [{"name": name, "conclusion": "success"} for name in jobs]
        + [{"name": "release-manifest", "conclusion": "skipped"}],
    }


class ImpactTests(unittest.TestCase):
    def test_low_medium_high_and_multiple(self):
        for path, risk in [("src/components/automation/Workflow.vue", "LOW"), ("src/styles/app.css", "LOW"),
                           ("backend/app/api/ledger.py", "MEDIUM"), ("backend/app/sync/engine.py", "HIGH")]:
            with self.subTest(path=path):
                self.assertEqual(analyze([path], BASELINE)["risk"], risk)
        result = analyze(["src/styles/app.css", "backend/app/api/ledger.py"], BASELINE)
        self.assertEqual(result["risk"], "MEDIUM")
        self.assertEqual(result["changedAreas"], ["backend", "src"])

    def test_unchanged_and_automation_ui_inherit(self):
        for paths in ([], ["src/components/automation/Workflow.vue"]):
            result = analyze(paths, BASELINE)
            self.assertFalse(result["invalidatedValidation"])
            self.assertFalse(result["fullCrossDeviceE2ERequired"])

    def test_sync_conflict_and_migration_invalidate(self):
        for path in ("backend/app/sync/engine.py", "backend/app/sync/conflicts.py", "backend/migrations/versions/0018.py"):
            result = analyze([path], BASELINE)
            self.assertIn("keep-local", result["invalidatedValidation"])
            self.assertIn("keep-remote", result["invalidatedValidation"])
            self.assertTrue(result["fullCrossDeviceE2ERequired"])
        self.assertIn("offline-recovery", analyze(["backend/app/sync/engine.py"], BASELINE)["invalidatedValidation"])

    def test_platform_specific_packaging(self):
        result = analyze(["src-tauri/tauri.windows.conf.json"], BASELINE)
        self.assertEqual(result["invalidatedValidation"], ["windows-desktop"])
        self.assertIn("macos-desktop", result["reusedValidation"])
        self.assertIn("keep-local", result["reusedValidation"])
        result = analyze(["src-tauri/tauri.macos.conf.json"], BASELINE)
        self.assertEqual(result["invalidatedValidation"], ["macos-desktop"])

    def test_identity_unknown_and_failed_baseline_are_conservative(self):
        for path in ("backend/app/security.py", "unexpected/new-file"):
            self.assertTrue(analyze([path], BASELINE)["invalidatedValidation"])
        baseline = json.loads(json.dumps(BASELINE))
        baseline["validations"]["keep-local"]["status"] = "FAIL"
        self.assertEqual(analyze([], baseline)["validations"]["keep-local"], "INVALIDATED")

    def test_selected_range_does_not_hide_earlier_sync_changes(self):
        result = analyze(["src/foo.css"], BASELINE, ["src/foo.css", "backend/app/sync/engine.py"])
        self.assertIn("offline-recovery", result["invalidatedValidation"])

    def test_version_only_is_metadata_but_dependency_changes_are_high(self):
        self.assertEqual(classify("package.json", metadata=True), ("MEDIUM", "release-metadata"))
        self.assertEqual(classify("package.json"), ("HIGH", "packaging"))

    def test_git_inputs_staged_untracked_deleted_renamed_and_version_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
            git("init")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "backend/app/sync").mkdir(parents=True)
            engine = root / "backend/app/sync/engine.py"
            engine.write_text("original")
            (root / "package.json").write_text('{"version":"0.6.0","dependencies":{}}')
            git("add", ".")
            git("commit", "-m", "baseline")
            baseline = json.loads(json.dumps(BASELINE))
            baseline["baselineCommit"] = git("rev-parse", "HEAD").stdout.decode().strip()
            (root / ".validation-baseline.json").write_text(json.dumps(baseline))
            (root / "package.json").write_text('{"version":"0.6.1","dependencies":{}}')
            git("add", "package.json")
            (root / "docs").mkdir()
            (root / "docs/a.md").write_text("untracked")
            args = argparse.Namespace(base=None, head="HEAD", include_worktree=False)
            result = plan(args, root)
            self.assertIn("docs/a.md", result["changedFiles"])
            self.assertEqual(result["risk"], "MEDIUM")
            self.assertFalse(result["invalidatedValidation"])
            (root / "package.json").write_text('{"version":"0.6.1","dependencies":{"new":"1"}}')
            self.assertIn("packaging", plan(args, root)["changedBoundaries"])
            git("mv", "backend/app/sync/engine.py", "backend/app/renamed.py")
            result = plan(args, root)
            self.assertIn("sync", result["changedBoundaries"])
            self.assertIn("offline-recovery", result["invalidatedValidation"])
            (root / "docs/a.md").write_bytes(b"Windows\r\nline endings\r\n")
            with patch.object(release, "ROOT", root):
                before_commit = release.fingerprint(plan(args, root))
            git("add", ".")
            git("commit", "-m", "rename")
            args.base = baseline["baselineCommit"]
            args.include_worktree = False
            self.assertIn("sync", plan(args, root)["changedBoundaries"])
            with patch.object(release, "ROOT", root):
                self.assertEqual(before_commit, release.fingerprint(plan(args, root)))
                (root / "docs/a.md").write_text("changed after test")
                args.include_worktree = True
                self.assertNotEqual(before_commit, release.fingerprint(plan(args, root)))

    def test_report_never_claims_unexecuted_smoke(self):
        result = analyze(["src-tauri/src/backend_startup.rs"], BASELINE)
        self.assertIn("packaged-smoke", result["requiredValidation"])
        self.assertNotIn("packaged-smoke", release.commands(result))
        self.assertEqual(release.ci_status(None, "head")["status"], "NOT_RUN")

    def test_ci_required_jobs_for_real_workflow(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        branch_jobs = {
            "validation-impact", "frontend", "contracts", "backend", "backend-postgres",
            "device-client", "openclaw-adapter", "agent-node-and-edge", "desktop-windows",
            "desktop-macos",
        }
        self.assertEqual(release.required_jobs_for(workflow, False), branch_jobs)
        self.assertEqual(release.required_jobs_for(workflow, True), branch_jobs | {"release-manifest"})

    def test_ci_requires_exact_commit_and_all_jobs_success(self):
        run = ci_run("main")
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "PASS")
            with self.assertRaises(ValueError):
                release.ci_status("123", "other")
        run["jobs"][0]["conclusion"] = "skipped"
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "FAIL")
        run["jobs"][0]["conclusion"] = "success"
        run["jobs"][8]["conclusion"] = "failure"
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "FAIL")
        run["jobs"][8]["conclusion"] = "success"
        run.update(status="in_progress", conclusion="")
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "PENDING")
        run["workflowName"] = "Other workflow"
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            with self.assertRaises(ValueError):
                release.ci_status("123", "current")
        run.update(workflowName="CI", status="completed", conclusion="success", jobs=[])
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "FAIL")

    def test_ci_tag_requires_release_manifest_success(self):
        run = ci_run("v0.9.16")
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "FAIL")
        run["jobs"][-1]["conclusion"] = "success"
        with patch.object(release.subprocess, "run", return_value=SimpleResult(json.dumps(run))):
            self.assertEqual(release.ci_status("123", "current")["status"], "PASS")


class ReleaseCandidateTests(unittest.TestCase):
    version = "1.2.3"
    base = "https://assets.example.invalid/studiolo/v1.2.3"
    exe = "Studiolo_1.2.3_x64-setup.exe"
    apk = "Studiolo_1.2.3_arm64-release.apk"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / "release"
        self.feed = self.root / "channel"
        self.release.mkdir()
        self.feed.mkdir()
        self.make_snapshot()

    def make_snapshot(self):
        files = {self.exe: b"windows-123", self.exe + ".sig": b"fixture-signature\n", self.apk: b"android-123"}
        sums = []
        for name, data in files.items():
            (self.release / name).write_bytes(data)
            sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
        (self.root / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n")
        (self.feed / "windows-download.exe").write_bytes(files[self.exe])
        (self.feed / "android-proxy.apk").write_bytes(files[self.apk])
        self.windows = {"version": self.version, "platforms": {"windows-x86_64": {
            "url": f"{self.base}/{self.exe}", "signature": "fixture-signature"}}}
        self.android = {"version": self.version, "url": f"{self.base}/{self.apk}",
                        "sha256": hashlib.sha256(files[self.apk]).hexdigest(), "size": len(files[self.apk])}
        self.write_feeds()

    def write_feeds(self):
        (self.feed / "latest.json").write_text(json.dumps(self.windows))
        (self.feed / "android.json").write_text(json.dumps(self.android))

    def verify(self):
        return verify_candidate(self.root, self.version, self.base)

    def blocked(self, platform, reason):
        report = self.verify()
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report[platform]["status"], "BLOCKED")
        self.assertIn(reason, report[platform]["reason"])
        other = "android" if platform == "windows" else "windows"
        self.assertEqual(report[other]["status"], "PASS")

    def test_offline_cli_positive_negative_and_retry(self):
        command = [sys.executable, str(ROOT / "scripts/verify_release_candidate.py"), "--stage", str(self.root),
                   "--version", self.version, "--asset-base-url", self.base]
        # Feed metadata remains unchanged; only the bytes served by /apk go stale.
        proxy = self.feed / "android-proxy.apk"
        for contents, code in [(b"android-123", 0), (b"android-122", 1), (b"android-123", 0)]:
            proxy.write_bytes(contents)
            output = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(output.returncode, code, output.stderr)
            report = json.loads(output.stdout)
            self.assertEqual(report["status"], "PASS" if code == 0 else "BLOCKED")
            self.assertEqual(report["windows"]["status"], "PASS")
            self.assertIn("native-install-or-rollback", report["notChecked"])
            if code:
                self.assertIn("android-proxy.apk", report["android"]["reason"])
            else:
                self.assertEqual(report["android"]["sha256"], self.android["sha256"])

    def test_missing_windows_package_is_not_proved_by_signature(self):
        (self.release / self.exe).unlink()
        self.blocked("windows", "missing")

    def test_missing_platform_entry(self):
        self.windows["platforms"] = {}
        self.write_feeds()
        self.blocked("windows", "missing windows-x86_64")

    def test_ignored_empty_or_changed_windows_signature_fails(self):
        sig = self.release / (self.exe + ".sig")
        for value in ["", "other-signature"]:
            with self.subTest(value=value):
                sig.write_text(value)
                self.blocked("windows", "signature absent or differs")
        self.windows["platforms"]["windows-x86_64"]["signature"] = "other-signature"
        self.write_feeds()
        self.blocked("windows", "SHA-256 differs")

    def test_damaged_windows_package_and_stale_download(self):
        for file in [self.release / self.exe, self.feed / "windows-download.exe"]:
            with self.subTest(name=file.name):
                self.make_snapshot()
                file.write_bytes(b"windows-122")
                self.blocked("windows", "SHA-256 differs")

    def test_missing_android_record_or_package(self):
        (self.feed / "android.json").unlink()
        self.blocked("android", "missing")
        self.make_snapshot()
        (self.release / self.apk).unlink()
        self.blocked("android", "missing")

    def test_android_feed_digest_and_size_are_required(self):
        for field, bad, reason in [("sha256", "0" * 64, "SHA-256 differs"), ("sha256", None, "invalid APK SHA-256"),
                                   ("size", True, "invalid APK size"), ("size", 999, "size differs")]:
            with self.subTest(field=field, bad=bad):
                self.make_snapshot()
                if bad is None:
                    self.android.pop(field)
                else:
                    self.android[field] = bad
                self.write_feeds()
                self.blocked("android", reason)

    def test_stale_version_and_wrong_asset_location_on_each_channel(self):
        for target in ["windows", "android"]:
            for field in ["version", "url"]:
                with self.subTest(target=target, field=field):
                    self.make_snapshot()
                    obj = self.windows if target == "windows" else self.android
                    if field == "url" and target == "windows":
                        obj = obj["platforms"]["windows-x86_64"]
                    obj[field] = obj[field].replace("1.2.3", "1.2.2", 1)
                    self.write_feeds()
                    self.blocked(target, "wrong")

    def test_alternate_expected_android_url_base(self):
        android_base = "https://mirror.example.invalid/downloads"
        self.android["url"] = android_base + "/" + self.apk
        self.write_feeds()
        self.blocked("android", "wrong APK asset URL")
        self.assertEqual(verify_candidate(self.root, self.version, self.base, android_base)["status"], "PASS")

    def test_unknown_inventory_or_duplicate_digest_never_passes(self):
        sums = self.root / "SHA256SUMS.txt"
        original = sums.read_text()
        for value in ["", "not-a-checksum", original + original.splitlines()[0] + "\n"]:
            with self.subTest(value=value[:5]):
                sums.write_text(value)
                report = self.verify()
                self.assertEqual(report["status"], "BLOCKED")
                self.assertEqual(report["windows"]["status"], "NOT_RUN")
        sums.write_text("\n".join(original.splitlines()[:-1]) + "\n")
        self.blocked("android", "missing from the build checksum inventory")

    def test_ambiguous_and_malformed_feed_are_rejected(self):
        feed = self.feed / "android.json"
        feed.write_text('{"version":"1.2.2",' + json.dumps(self.android)[1:])
        self.blocked("android", "duplicate JSON key")
        feed.write_text("[]")
        self.blocked("android", "expected a JSON object")
        # Python's permissive json.loads accepts this, but the client's JSON parser does not.
        feed.write_text('{"unused":Infinity,' + json.dumps(self.android)[1:])
        self.blocked("android", "invalid JSON number")

    def test_invalid_input_does_not_echo_credentials_or_accept_path_fragments(self):
        self.assertEqual(verify_candidate(self.root, "../1.2.3", self.base)["status"], "BLOCKED")
        report = verify_candidate(self.root, self.version, "https://owner:private-value@example.invalid/releases")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertNotIn("private-value", str(report))

    def test_green_source_checks_cannot_override_selected_failed_preflight(self):
        ci = {"status": "PASS"}
        checked = {"tooling": "PASS"}
        gate = release.release_gate(checked, ci, True, None)
        self.assertEqual(gate["releaseReadyScope"], "source-validation-only")
        self.assertEqual(gate["releaseCandidate"]["status"], "NOT_RUN")
        self.assertTrue(release.release_gate(checked, ci, True, self.verify())["releaseReady"])
        self.assertFalse(release.release_gate(checked, {"status": "NOT_RUN"}, True, self.verify())["releaseReady"])
        (self.feed / "android-proxy.apk").write_bytes(b"wrong")
        gate = release.release_gate(checked, ci, True, self.verify())
        self.assertTrue(gate["sourceValidationReady"])
        self.assertFalse(gate["releaseReady"])


class SimpleResult:
    def __init__(self, stdout):
        self.stdout, self.returncode = stdout, 0


if __name__ == "__main__":
    unittest.main()
