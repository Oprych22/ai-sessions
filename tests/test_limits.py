"""Plan usage strip: reads the status line's saved rate_limits, drops stale figures after their reset."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import limits  # noqa: E402

NOW = 1_800_000_000.0


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "limits.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rate_limits):
        self.path.write_text(json.dumps({"at": NOW - 60, "host": "srv", "rate_limits": rate_limits}))

    def test_no_file_or_junk_is_none(self):
        self.assertIsNone(limits.read(self.path, NOW))
        self.path.write_text("{not json")
        self.assertIsNone(limits.read(self.path, NOW))
        self.write({})
        self.assertIsNone(limits.read(self.path, NOW))

    def test_reads_both_windows_in_order(self):
        self.write({"seven_day": {"used_percentage": 26.4, "resets_at": NOW + 3 * 86400},
                    "five_hour": {"used_percentage": 64, "resets_at": NOW + 3000}})
        got = limits.read(self.path, NOW)
        self.assertEqual([w["key"] for w in got["windows"]], ["five_hour", "seven_day"])
        self.assertEqual(got["windows"][0]["pct"], 64.0)
        self.assertTrue(got["windows"][0]["resets"])
        self.assertEqual(got["at"], NOW - 60)

    def test_window_past_its_reset_reads_zero(self):
        self.write({"five_hour": {"used_percentage": 90, "resets_at": NOW - 10},
                    "seven_day": {"used_percentage": 40, "resets_at": NOW + 86400}})
        five, week = limits.read(self.path, NOW)["windows"]
        self.assertEqual(five["pct"], 0.0)
        self.assertTrue(five["reset_passed"])
        self.assertIsNone(five["resets"])
        self.assertEqual(week["pct"], 40.0)

    def test_missing_window_is_skipped(self):
        self.write({"seven_day": {"used_percentage": 5, "resets_at": NOW + 10}})
        self.assertEqual([w["key"] for w in limits.read(self.path, NOW)["windows"]], ["seven_day"])


if __name__ == "__main__":
    unittest.main()
