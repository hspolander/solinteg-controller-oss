"""Tests for scripts/services/unit_failed.py, the OnFailure= alert for the monitoring units.
Pins the per-unit cooldown (the watchdog fails every 2 min while
broken) and that a failed push is not recorded, so it retries on the next failure.

Run: py -m unittest scripts.tests.test_unit_failed -v   (from the repo root)
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services"))

import common  # noqa: E402
import unit_failed as uf  # noqa: E402

UNIT = "solinteg-healthcheck.service"


class UnitFailedTests(unittest.TestCase):
    def setUp(self):
        self.state_path = os.path.join(tempfile.mkdtemp(), "state.json")
        p = mock.patch.object(uf, "STATE_PATH", self.state_path)
        p.start()
        self.addCleanup(p.stop)
        self.sent = []
        self.ok = True
        p = mock.patch.object(uf.notify, "send",
                              side_effect=lambda t, m, **kw: self.sent.append(t) or self.ok)
        p.start()
        self.addCleanup(p.stop)

    def test_first_failure_pushes_and_names_the_unit(self):
        self.assertEqual(uf.main(["x", UNIT]), 0)
        self.assertEqual(self.sent, [f"Solinteg: {UNIT} failed"])
        self.assertIn(UNIT, common.read_json(self.state_path))

    def test_repeat_inside_the_cooldown_is_suppressed_per_unit(self):
        uf.main(["x", UNIT])
        uf.main(["x", UNIT])
        uf.main(["x", "solinteg-watchdog.service"])  # a different unit still alerts
        self.assertEqual(len(self.sent), 2)

    def test_repeat_after_the_cooldown_pushes_again(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=uf.COOLDOWN_S + 60)).isoformat()
        common.write_json_atomic(self.state_path, {UNIT: old})
        uf.main(["x", UNIT])
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_push_is_not_recorded(self):
        self.ok = False
        uf.main(["x", UNIT])
        self.assertIsNone(common.read_json(self.state_path))
        self.ok = True
        uf.main(["x", UNIT])
        self.assertEqual(len(self.sent), 2)

    def test_a_malformed_entry_alerts_rather_than_wedging(self):
        common.write_json_atomic(self.state_path, {UNIT: "not a date"})
        uf.main(["x", UNIT])
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
