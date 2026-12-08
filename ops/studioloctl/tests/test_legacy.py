"""Fixture based on the actual Mac Mini historical labels and launch locations."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase, mock

from test_read import A, B, Fixture, host
from studioloctl import cli, legacy


class LegacyFixture(Fixture):
    def __init__(self, home):
        super().__init__(home)
        root = home / "Projects/Nexa-LumaDock"
        (root / "backend").mkdir(parents=True)
        (root / "agent-node").mkdir()
        self.specs = {c: {} for c in host.LABEL}
        self.cwd = {123: root, 124: root / "agent-node"}
        self.jobs = {label: {"path": str(home / "Library/LaunchAgents" / f"{label}.plist"),
                             "state": "running", "pid": str(123 + i)}
                     for i, label in enumerate(host.LEGACY_LABEL.values())}
        self.observer = None

    def legacy_job(self, label, _path):
        return self.jobs.get(label)

    def legacy_listener(self, pid):
        return pid == 123

    def legacy_core_link(self, node_pid, core_pid):
        return (node_pid, core_pid) == (124, 123)

    def legacy_db_observation(self):
        self.calls.append("legacy_observer")
        return self.observer


class LegacyCases(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = LegacyFixture(Path(tmp.name).resolve())

    def test_real_legacy_core_and_node_reports_no_unearned_live_revision(self):
        x = host.deployment_status(probes=self.f)
        self.assertTrue(x["ok"])
        core, node = (x["components"][name] for name in ("core", "node"))
        self.assertEqual((core["layout"], core["runtime_version"], core["checkout_revision"]),
                         ("legacy", "0.9.22", B))
        self.assertIsNone(core["runtime_revision"])
        self.assertIsNone(node["runtime_version"])
        self.assertIsNone(node["runtime_revision"])
        self.assertEqual((node["core_link"], node["heartbeat"]), ("loopback_connected", "unknown"))

    def test_preflight_all_targets_stop_even_with_fresh_status_and_no_side_effect(self):
        self.f.observer = {"revision": "0038_dev_ticket_labels",
            "node_last_seen": datetime.now(timezone.utc).isoformat()}
        self.assertTrue(host.doctor(probes=self.f)["ok"])
        for target in ("core", "node", "both"):
            answer = host.upgrade_plan(target, A, probes=self.f)
            self.assertFalse(answer["ok"])
            self.assertEqual(answer["blockers"], ["legacy_layout_not_managed"])
            self.assertEqual(answer["changes"], [])
            self.assertIsNone(answer["resolved_revision"])
        self.assertNotIn("static_plan", self.f.calls)
        self.assertNotIn("pin", self.f.calls)

    def test_observer_cannot_claim_heartbeat_without_peer(self):
        self.f.observer = {"node_last_seen": datetime.now(timezone.utc).isoformat()}
        self.f.legacy_core_link = lambda *_: False
        x = host.component_status("node", probes=self.f)
        self.assertEqual((x["core_link"], x["heartbeat"]), ("unknown", "unknown"))
        self.assertNotIn("legacy_observer", self.f.calls)

    def test_arbitrary_cwd_or_disagreeing_launch_path_not_read(self):
        self.f.cwd[123] = self.f.home
        self.assertEqual(host.component_status("core", probes=self.f)["blockers"],
                         ["process_directory_mismatch"])
        self.f.jobs[host.LEGACY_LABEL["node"]]["path"] = "/tmp/other.plist"
        self.assertEqual(host.component_status("node", probes=self.f)["blockers"],
                         ["launch_profile_mismatch"])
        self.assertEqual(self.f.calls, [])

    def test_legacy_job_replacement_invalidates_core_health(self):
        name = host.LEGACY_LABEL["core"]
        job = self.f.jobs[name]
        self.f.health = mock.Mock(side_effect=lambda *_: (self.f.jobs[name].update(pid="999") or
                                                         {"version":"0.9.21"}))
        x = host.component_status("core", probes=self.f)
        self.assertIn("service_changed_during_probe", x["blockers"])
        self.assertIsNone(x["runtime_version"])

    def test_native_wildcard_is_legacy_diagnostics_only_and_reverse_pair_required(self):
        p = host.NativeProbes()
        p._capture = mock.Mock(return_value="p123\nn*:8000\n")
        self.assertTrue(p.legacy_listener(123))
        self.assertFalse(p.listener(123, "127.0.0.1", 8000))
        p._capture.side_effect = ["p124\nn127.0.0.1:10001->127.0.0.1:8000\n",
                                  "p123\nn127.0.0.1:8000->127.0.0.1:10002\n"]
        self.assertFalse(p.legacy_core_link(124, 123))
        p._capture.side_effect = ["p124\nn127.0.0.1:10001->127.0.0.1:8000\n",
                                  "p123\nn127.0.0.1:8000->127.0.0.1:10001\n"]
        self.assertTrue(p.legacy_core_link(124, 123))

    def test_observer_not_configured_or_overprivileged_fails_closed(self):
        home = self.f.home
        self.assertIsNone(legacy.observer(home))
        folder = home / ".studiolo/ctl-legacy-observer"
        folder.mkdir(mode=0o700, parents=True)
        profile, pgpass = folder / "profile.json", folder / "pgpass"
        profile.write_text(json.dumps(dict(node_id="123e4567-e89b-42d3-a456-426614174000",
            bin_dir="/usr/local/opt/postgresql@16/bin", port=5432, database="studiolo", user="observer")))
        pgpass.touch(mode=0o600)
        profile.chmod(0o600)
        with mock.patch.object(legacy, "_Observer") as db:
            db.return_value.observer_safe.return_value = False
            self.assertIsNone(legacy.observer(home))
            db.return_value.schema.assert_not_called()
            db.return_value.single_heartbeat.assert_not_called()
            self.assertEqual(db.call_args.args[1]["PGHOST"], "127.0.0.1")
        pgpass.unlink()
        pgpass.symlink_to(profile)
        with mock.patch.object(legacy, "_Observer") as db:
            self.assertIsNone(legacy.observer(home))
            db.assert_not_called()

    def test_cli_json_exit_code_and_output(self):
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(host, "NativeProbes", return_value=self.f), contextlib.redirect_stdout(out):
            rc = cli.main(["--json", "upgrade", "--target", "both", "--to", A, "--dry-run"])
        parsed = json.loads(out.getvalue())
        self.assertEqual(rc, 1)
        self.assertEqual(parsed["components"]["node"]["core_link"], "loopback_connected")
        self.assertEqual(parsed["blockers"], ["legacy_layout_not_managed"])
