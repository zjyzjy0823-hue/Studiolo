"""The optional daemon reason changes reporting, never what is allowed to switch."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ops"))
from studioloctl import launch
from studioloctl.managed import Block


class GatewayBlock(unittest.TestCase):
    nonce = "a" * 32
    code = "external_gateway_drain_unsupported"

    def setUp(self):
        self.l = launch.Launch(SimpleNamespace(state=Path("/fixture"), node_id="fixture"))
        self.l.live = mock.Mock(return_value=101)
        self.clock = SimpleNamespace(time=lambda: 200, monotonic=mock.Mock(side_effect=[0, 73]),
                                     sleep=mock.Mock())
        self.pg = mock.Mock()

    def gate(self, **extra):
        fields = {"nonce": self.nonce, "pid": 101, "node_id": "fixture", "ts": 199, "idle": False,
                  "blocker": self.code}
        with mock.patch.object(launch, "read_json", side_effect=[{"nonce": self.nonce}, fields | extra]), \
                mock.patch.object(launch, "time", self.clock):
            return self.l.fenced(self.nonce, "a" * 40, self.pg)

    def test_matching_fresh_negative_exits_before_poll_or_database(self):
        with self.assertRaisesRegex(Block, "^" + self.code + "$"):
            self.gate()
        self.clock.sleep.assert_not_called()
        self.pg.heartbeat.assert_not_called()

    def test_stale_or_mismatched_negative_does_not_authorize_or_misdiagnose(self):
        for bad in ({"ts": 100}, {"nonce": "b" * 32}, {"pid": 3}, {"node_id": "other"},
                    {"idle": True}, {"blocker": "provider_supplied_raw_text"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(Block, "^node_busy_or_quiescence_unverified$"):
                self.clock.monotonic.side_effect = [0, 73]
                self.gate(**bad)

    def test_old_positive_without_extension_still_works(self):
        with mock.patch.object(launch, "read_json", side_effect=[
            {"nonce": self.nonce}, {"nonce": self.nonce, "pid": 101, "node_id": "fixture",
                                    "ts": 199, "idle": True},
        ]), mock.patch.object(launch, "time", self.clock):
            self.assertEqual(self.l.fenced(self.nonce, "a" * 40, self.pg), 101)
