"""VM 內排程器（2026-12-08 起取代 launchd / GH cron；fly.io 單機、唯一寫入者）。

全部以 UTC 定義（VM 時區 = UTC）。台北 = UTC+8，換算後與 launchd 時代同一組時刻：
  us_open_book  週一至週五 13:24、14:24 UTC（台北 21:24 / 22:24）。兩個觸發都開，
                由收集器的 --max-wait-min DST 雙胞胎機制只讓「距 09:25 ET 視窗 ≤15 分」那個真的錄
                （EST：14:24 UTC 錄；EDT：13:24 UTC 錄）。
  oi_snapshot   偶數整點（每次長跑 120 分）
  funding       00:10、08:10、16:10 UTC
  health        17:10 UTC（= 台北 01:10，頻率照舊）
  funding_tripwire 00:20 UTC 每日（CC1b 絆線，2026-12-27 起）
  alt_book      02:30 asia、09:30 europe、15:00 us、21:30 late（UTC；S-XS1 宇宙山寨盤口，2026-12-20 起）
只用標準庫；每分鐘對齊一次，命中就以背景行程跑 run.sh（單例鎖在 run.sh 內）。重啟期間錯過的觸發不補跑。
"""
import subprocess
import sys
import time
from datetime import datetime, timezone

RUN = "/app/run.sh"
BOOK = ["--lead-min", "5", "--duration-min", "90", "--max-wait-min", "15"]
JOBS = [
    # (collector, args, minute, hours, weekdays[Mon=0])
    ("us_open_book", BOOK, 24, {13, 14}, {0, 1, 2, 3, 4}),
    ("oi_snapshot", ["--duration-min", "120"], 0, set(range(0, 24, 2)), None),
    ("funding", [], 10, {0, 8, 16}, None),
    ("health", [], 10, {17}, None),
    ("funding_tripwire", [], 20, {0}, None),
    ("alt_book", ["--slot", "asia"], 30, {2}, None),
    ("alt_book", ["--slot", "europe"], 30, {9}, None),
    ("alt_book", ["--slot", "us"], 0, {15}, None),
    ("alt_book", ["--slot", "late"], 30, {21}, None),
]


def due(now: datetime):
    for c, args, m, hours, wd in JOBS:
        if now.minute == m and now.hour in hours and (wd is None or now.weekday() in wd):
            yield c, args


def main():
    print(f"[sched] start {datetime.now(timezone.utc).isoformat()} jobs={[j[0] for j in JOBS]}", flush=True)
    last = None
    while True:
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        if now != last:
            for c, args in due(now):
                print(f"[sched] {now.isoformat()} fire {c} {' '.join(args)}", flush=True)
                subprocess.Popen(["bash", RUN, c, *args])
            last = now
        time.sleep(60 - datetime.now(timezone.utc).second + 1)


if __name__ == "__main__":
    sys.exit(main())
