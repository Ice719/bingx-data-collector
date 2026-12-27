"""離線單元測試（不打網路）：python3 -m unittest discover -s tests"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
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
        ok = {"ok": True, "spread_bps": 1.0, "bids": [[99.0, 1.0]], "asks": [[101.0, 1.0]], "depth_usd_bid": 99.0}
        self.assertTrue(summarize([ok, ok])["quote_frozen"])
        moved = {**ok, "bids": [[99.5, 1.0]]}
        self.assertFalse(summarize([ok, moved])["quote_frozen"])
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


class TestEffectiveSpread(unittest.TestCase):
    def test_vwap_and_eff_spread(self):
        from collectors.us_open_book import effective_spreads, vwap_fill
        asks = [[101.0, 1.0], [102.0, 10.0]]   # 第一檔 $101
        bids = [[99.0, 1.0], [98.0, 10.0]]     # 第一檔 $99
        # 買 $100：全在第一檔 → 均價 101
        self.assertAlmostEqual(vwap_fill(asks, 100), 101.0)
        # 買 $500：$101 @101 + $399 @102 → qty = 1 + 399/102
        self.assertAlmostEqual(vwap_fill(asks, 500), 500 / (1 + 399 / 102))
        self.assertIsNone(vwap_fill(asks, 5000))  # 深度不足
        e = effective_spreads(bids, asks)
        # 賣 $100：第一檔只有 $99 → 溢到 98；均價 = 100 / (1 + 1/98)
        sell = 100 / (1 + 1 / 98)
        self.assertAlmostEqual(e["eff_spread_bps_100"], round((101 - sell) / 100 * 1e4, 4))
        self.assertGreater(e["eff_spread_bps_500"], e["eff_spread_bps_100"])


class TestHealth(unittest.TestCase):
    def test_stale_oi_fails(self):
        import tempfile, importlib, json as _j
        with tempfile.TemporaryDirectory() as d:
            os.environ["BDC_DATA_DIR"] = d
            import bdc.store, collectors.health as h
            importlib.reload(bdc.store); importlib.reload(h)
            p = Path(d) / "oi" / "BTC-USDT" / "2026-12-02.jsonl"
            p.parent.mkdir(parents=True)
            p.write_text(_j.dumps({"ok": True, "fetched_utc": "2026-12-02T06:00:00.000Z"}) + "\n")
            now = datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc)
            fresh = {r["check"]: r["pass"] for r in h.check_oi(now)}
            self.assertTrue(fresh["oi.BTC-USDT.freshness"])
            self.assertFalse(fresh["oi.BTC-USDT.samples_24h"])  # 只有 1 個樣本 < 200
            self.assertFalse(fresh["oi.scheduled_runs_24h"])
            stale = {r["check"]: r["pass"] for r in h.check_oi(now + timedelta(hours=4))}
            self.assertFalse(stale["oi.BTC-USDT.freshness"])
            del os.environ["BDC_DATA_DIR"]
            importlib.reload(bdc.store); importlib.reload(h)


class TestAltBook(unittest.TestCase):
    class _C:
        def __init__(self, fails):
            self.fails = fails

        def depth(self, sym, n):
            if self.fails > 0:
                self.fails -= 1
                raise ValueError("boom")
            return {"T": 1, "bids": [[99.0, 10.0], [98.0, 100.0]], "asks": [[101.0, 10.0], [102.0, 100.0]]}

    def test_retry_then_ok_and_explicit_fail(self):
        from collectors.alt_book import fetch
        r = fetch(self._C(1), "X-USDT", {"symbol": "X-USDT"}, 0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["attempt"], 2)
        self.assertIsNotNone(r["eff_spread_bps_1000"])
        r = fetch(self._C(2), "X-USDT", {"symbol": "X-USDT"}, 0)
        self.assertFalse(r["ok"])
        self.assertIn("boom", r["error"]["msg"])

    def test_schedule_slots(self):
        import importlib.util
        from datetime import datetime, timezone
        spec = importlib.util.spec_from_file_location("sched", Path(__file__).resolve().parent.parent / "deploy" / "fly" / "sched.py")
        sched = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sched)
        fired = [(h, m) for h in range(24) for m in range(60)
                 for c, a in sched.due(datetime(2026, 12, 21, h, m, tzinfo=timezone.utc)) if c == "alt_book"]
        self.assertEqual(fired, [(2, 30), (9, 30), (15, 0), (21, 30)])


class TestTripwire(unittest.TestCase):
    def test_streak_and_gap(self):
        from datetime import date
        from collectors.funding_tripwire import streak_days
        rows = [{"date": f"2027-01-{d:02d}", "median30_bps": v} for d, v in
                [(1, 3.0), (2, 3.0), (3, 2.4), (4, 2.6), (5, 2.6), (6, 2.6), (7, 2.6), (8, 2.6), (9, 2.6), (10, 2.6)]]
        self.assertEqual(streak_days(rows, date(2027, 1, 10)), 7)
        self.assertEqual(streak_days(rows, date(2027, 1, 11)), 0)                 # 今天沒資料
        rows2 = [r for r in rows if r["date"] != "2027-01-07"]
        self.assertEqual(streak_days(rows2, date(2027, 1, 10)), 3)               # 缺一天即中斷

    def test_no_tg_env_returns_false(self):
        import os
        from collectors.funding_tripwire import send_tg
        for k in ("TG_BOT_TOKEN", "TG_CHAT_ID"):
            os.environ.pop(k, None)
        self.assertFalse(send_tg("x"))


class TestSchedulerStartupRecord(unittest.TestCase):
    """deploy/fly/sched.py 開機啟動記錄（2026-12-27）：重啟前仍持鎖的 run 記為 INTERRUPTED_BY_RESTART，啟動列含 machine/release version，鎖被清。"""

    def test_startup_record_logs_interrupted_runs(self):
        import importlib.util
        import json
        import tempfile
        root = Path(tempfile.mkdtemp())
        (root / "locks" / "oi_snapshot").mkdir(parents=True)
        (root / "locks" / "oi_snapshot" / "pid").write_text("603\n")
        (root / "repo" / "data").mkdir(parents=True)
        os.environ.update({"FLY_MACHINE_ID": "m-test", "FLY_MACHINE_VERSION": "01TESTVER", "FLY_IMAGE_REF": "img:test"})
        try:
            spec = importlib.util.spec_from_file_location("sched", Path(__file__).resolve().parent.parent / "deploy" / "fly" / "sched.py")
            sched = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sched)
            now = datetime(2026, 12, 27, 16, 3, 37, tzinfo=timezone.utc)
            row = sched.startup_record(root, now, release_version=4)
        finally:
            for k in ("FLY_MACHINE_ID", "FLY_MACHINE_VERSION", "FLY_IMAGE_REF"):
                os.environ.pop(k, None)
        self.assertEqual(row["release_version"], 4)
        self.assertEqual(row["machine_version"], "01TESTVER")
        self.assertEqual([i["collector"] for i in row["interrupted"]], ["oi_snapshot"])
        srow = json.loads((root / "repo" / "data" / "_runs" / "_scheduler" / "2026-12.jsonl").read_text().splitlines()[-1])
        self.assertEqual(srow["kind"], "scheduler_start")
        self.assertEqual(srow["started_utc"], "2026-12-27T16:03:37Z")
        crow = json.loads((root / "repo" / "data" / "_runs" / "oi_snapshot" / "2026-12.jsonl").read_text().splitlines()[-1])
        self.assertEqual(crow["status"], "INTERRUPTED_BY_RESTART")
        self.assertEqual(crow["trigger"], "restart")                      # health 不算排程 run
        self.assertEqual(list((root / "locks").iterdir()), [])            # 鎖已清
        # 乾淨開機：無中斷
        row2 = sched.startup_record(root, now, release_version=None)
        self.assertEqual(row2["interrupted"], [])


class TestRunTimeout(unittest.TestCase):
    """deploy/fly/run.sh 硬性超時（2026-12-27）：掛起的收集器在槽長到時被 kill、記 TIMEOUT_KILL、釋放單例鎖，下一槽正常啟動。
    需要 GNU coreutils `timeout`（VM 映像 python:3.14-slim 內建）；本機沒有則 skip——以 docker 跑同映像驗證。"""

    def test_hang_is_killed_and_next_slot_runs(self):
        import json
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("timeout"):
            self.skipTest("GNU timeout not available (run inside python:3.14-slim)")
        root = Path(tempfile.mkdtemp())
        repo = root / "repo"
        (repo / "collectors").mkdir(parents=True)
        (repo / "collectors" / "hang.py").write_text("import time\nwhile True:\n    time.sleep(1)\n")
        run_sh = Path(__file__).resolve().parent.parent / "deploy" / "fly" / "run.sh"
        env = {**os.environ, "BDC_ROOT": str(root), "BDC_SKIP_GIT": "1", "BDC_MAX_S": "2"}
        p1 = subprocess.run(["bash", str(run_sh), "hang"], env=env, capture_output=True, text=True, timeout=60)
        self.assertIn("TIMEOUT_KILL hang", p1.stdout)
        runs = list((repo / "data" / "_runs" / "hang").glob("*.jsonl"))
        self.assertTrue(runs)
        row = json.loads(runs[0].read_text().splitlines()[-1])
        self.assertEqual(row["status"], "TIMEOUT_KILL")
        errs = list((repo / "data" / "_errors" / "hang").glob("*.jsonl"))
        self.assertEqual(json.loads(errs[0].read_text().splitlines()[-1])["kind"], "timeout_kill")
        self.assertFalse((root / "locks" / "hang").exists())                 # 鎖已釋放
        # 下一槽：同一收集器（這次正常結束）必須真的啟動，而不是 "already running → skip"
        (repo / "collectors" / "hang.py").write_text("print('ran ok')\n")
        p2 = subprocess.run(["bash", str(run_sh), "hang"], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotIn("already running", p2.stdout)
        self.assertIn("ran ok", p2.stdout)
        self.assertIn("collector rc=0", p2.stdout)
