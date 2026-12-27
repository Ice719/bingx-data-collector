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

開機啟動記錄（2026-12-27 擁有者指示）：排程器啟動時、清單例鎖之前，
  - 寫一列到 data/_runs/_scheduler/<YYYY-MM>.jsonl：machine id / machine version / release version / image、
    jobs，以及「重啟時仍持鎖」= 被這次重啟（deploy 或當機）中斷的 run；
  - 對每個被中斷的收集器另寫一列 status=INTERRUPTED_BY_RESTART 到 data/_runs/<collector>/<YYYY-MM>.jsonl
    （trigger="restart"：health 不把它算成排程 run，也不算 crash）。
  這些檔落在 /data/repo 工作樹，下一個 run 的 commit_push（git add data）即推送入庫——部署造成的槽位中斷在 repo 內自我記錄。
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

RUN = "/app/run.sh"
ROOT = Path(os.environ.get("BDC_ROOT", "/data"))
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


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fly_release_version(timeout: float = 2.0):
    """經機器內 /.fly/api socket 讀本機 metadata.fly_release_version（= fly status 的 VERSION 欄）；取不到回 None。"""
    app, mid = os.environ.get("FLY_APP_NAME"), os.environ.get("FLY_MACHINE_ID")
    if not (app and mid and os.path.exists("/.fly/api")):
        return None

    class _UC(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(timeout)
            self.sock.connect("/.fly/api")
    try:
        c = _UC("localhost", timeout=timeout)
        c.request("GET", f"/v1/apps/{app}/machines/{mid}")
        r = c.getresponse()
        if r.status != 200:
            return None
        v = (json.loads(r.read()).get("config") or {}).get("metadata", {}).get("fly_release_version")
        return int(v) if v is not None and str(v).isdigit() else v
    except Exception:
        return None


def startup_record(root: Path = ROOT, now: datetime | None = None, release_version=None) -> dict:
    """偵測重啟前仍持鎖（= 被中斷）的 run、寫啟動記錄、清鎖。回傳寫入的啟動列。"""
    now = now or datetime.now(timezone.utc)
    stamp, mon = now.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m")
    locks, data = root / "locks", root / "repo" / "data"
    interrupted = []
    if locks.is_dir():
        for d in sorted(p for p in locks.iterdir() if p.is_dir()):
            interrupted.append({"collector": d.name, "lock_since_utc": _iso(d.stat().st_mtime)})
    row = {"v": 1, "kind": "scheduler_start", "started_utc": stamp,
           "machine_id": os.environ.get("FLY_MACHINE_ID"), "machine_version": os.environ.get("FLY_MACHINE_VERSION"),
           "release_version": release_version, "image_ref": os.environ.get("FLY_IMAGE_REF"),
           "region": os.environ.get("FLY_REGION"), "jobs": [j[0] for j in JOBS], "interrupted": interrupted}
    try:
        (data / "_runs" / "_scheduler").mkdir(parents=True, exist_ok=True)
        with open(data / "_runs" / "_scheduler" / f"{mon}.jsonl", "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        for it in interrupted:
            (data / "_runs" / it["collector"]).mkdir(parents=True, exist_ok=True)
            with open(data / "_runs" / it["collector"] / f"{mon}.jsonl", "a") as f:
                f.write(json.dumps({"v": 1, "collector": it["collector"], "trigger": "restart",
                                    "status": "INTERRUPTED_BY_RESTART", "lock_since_utc": it["lock_since_utc"],
                                    "detected_utc": stamp, "release_version": release_version}, ensure_ascii=False) + "\n")
    except OSError as e:                                          # 記錄失敗不得擋住排程器
        print(f"[sched] WARN startup record failed: {e}", flush=True)
    if locks.is_dir():
        for d in locks.iterdir():                                 # 重開機後舊行程必然已死
            shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink(missing_ok=True)
    return row


def main():
    rec = startup_record(release_version=fly_release_version())
    print(f"[sched] start {rec['started_utc']} release=v{rec['release_version']} machine_version={rec['machine_version']} "
          f"interrupted={[i['collector'] for i in rec['interrupted']]} jobs={rec['jobs']}", flush=True)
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
