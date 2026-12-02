"""離線單元測試（不打網路）：python3 -m unittest discover -s tests"""
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collectors.funding import find_gaps  # noqa: E402
from collectors.us_open_book import CRON_FOR_OFFSET, et_offset_hours, summarize, window_for  # noqa: E402
from bdc.store import RunMeta  # noqa: E402

H = 3_600_000


class TestWindow(unittest.TestCase):
    def test_edt_window(self):  # 2026-07-01 EDT：09:20 ET = 13:20 UTC
        s, e = window_for(datetime(2026, 7, 1, 13, 0, tzinfo=timezone.utc), 10, 90)
        self.assertEqual((s.hour, s.minute, e.hour, e.minute), (13, 20, 14, 50))

    def test_est_window(self):  # 2026-12-02 EST：09:20 ET = 14:20 UTC
        s, _ = window_for(datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc), 10, 90)
        self.assertEqual((s.hour, s.minute), (14, 20))

    def test_dst_twin_mapping(self):
        self.assertEqual(et_offset_hours(datetime(2026, 7, 1, 13, tzinfo=timezone.utc)), -4)
        self.assertEqual(et_offset_hours(datetime(2026, 12, 2, 14, tzinfo=timezone.utc)), -5)
        self.assertEqual(set(CRON_FOR_OFFSET.values()), {-4, -5})


class TestGaps(unittest.TestCase):
    def test_no_gap(self):
        self.assertEqual(find_gaps([0, 8 * H, 16 * H], 8), [])

    def test_gap(self):
        g = find_gaps([0, 8 * H, 40 * H], 8)
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["missing_intervals"], 3.0)


class TestSummarize(unittest.TestCase):
    def test_frozen_and_no_quotes(self):
        ok = {"ok": True, "spread_bps": 1.0, "last_update_id": 7}
        self.assertTrue(summarize([ok, ok])["quote_frozen"])
        self.assertTrue(summarize([{"ok": False, "error": {"msg": "x"}}])["no_quotes"])


class TestRunMeta(unittest.TestCase):
    def test_local_has_no_slot(self):
        for k in ("GITHUB_EVENT_NAME", "GITHUB_RUN_ID", "GITHUB_TOKEN"):
            os.environ.pop(k, None)
        m = RunMeta("t", 300)
        self.assertIsNone(m.sched_slot)
        st = m.stamp(datetime.now(timezone.utc), 300)
        self.assertIsNone(st["lag_s"])
        self.assertFalse(st["degraded"])


if __name__ == "__main__":
    unittest.main()
