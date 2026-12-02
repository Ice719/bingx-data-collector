"""JSONL append-only 寫入 + 執行中繼資料（排程時間 vs 實際時間）。

時間戳原則（degraded 顯式記錄，不假裝準時）：
- GitHub Actions 的 schedule 事件不會告訴我們「原本排定的時刻」，只給 cron 字串；
  run 本身也常延遲數分鐘到數十分鐘。
- 因此每筆資料同時記：
    sched_slot_utc   = floor(run_created_utc, 排程週期)  ← 推定值，若延遲 > 一個週期會推錯
    run_created_utc  = GitHub 建立這次 run 的時間（GitHub API 取得；取不到為 null）
    fetched_utc      = 我們實際拿到交易所回應的時間
    lag_s            = fetched - sched_slot
  延遲超過門檻 → degraded=true，degraded_reasons 寫明原因。
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BDC_DATA_DIR", REPO_ROOT / "data"))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z") if dt else None


def ms_to_iso(ms: int | float | None) -> str | None:
    return iso(datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)) if ms else None


def append_jsonl(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _github_run_created() -> datetime | None:
    repo, run_id, token = (os.environ.get(k) for k in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_TOKEN"))
    if not (repo and run_id and token):
        return None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/runs/{run_id}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            created = json.loads(resp.read())["created_at"]
        return datetime.fromisoformat(created.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001 — 取不到就記 null，由 run_meta_error 顯式標記
        return None


class RunMeta:
    """一次收集器執行的中繼資料；所有資料列都帶上它的摘要。"""

    def __init__(self, collector: str, period_s: int | None):
        self.collector = collector
        self.period_s = period_s
        self.trigger = os.environ.get("GITHUB_EVENT_NAME", "local")
        self.run_id = os.environ.get("GITHUB_RUN_ID")
        self.cron = os.environ.get("BDC_SCHEDULE") or None
        self.started = utcnow()
        self.run_created = _github_run_created()
        self.meta_errors: list[str] = []
        if self.trigger != "local" and self.run_created is None:
            self.meta_errors.append("run_created_unavailable")
        base = self.run_created or self.started
        if self.trigger == "schedule" and period_s:
            ts = int(base.timestamp()) // period_s * period_s
            self.sched_slot = datetime.fromtimestamp(ts, tz=timezone.utc)
        else:
            self.sched_slot = None  # 手動/本地觸發沒有「排程時間」

    def stamp(self, fetched: datetime, late_threshold_s: float | None = None) -> dict:
        lag = (fetched - self.sched_slot).total_seconds() if self.sched_slot else None
        reasons = list(self.meta_errors)
        if lag is not None and late_threshold_s is not None and lag > late_threshold_s:
            reasons.append(f"late_vs_slot>{int(late_threshold_s)}s")
        return {
            "sched_slot_utc": iso(self.sched_slot),
            "run_created_utc": iso(self.run_created),
            "fetched_utc": iso(fetched),
            "lag_s": round(lag, 3) if lag is not None else None,
            "trigger": self.trigger,
            "run_id": self.run_id,
            "degraded": bool(reasons),
            "degraded_reasons": reasons,
        }

    def write_run_log(self, summary: dict) -> Path:
        """每次執行一行；缺行 = 該次排程根本沒跑（斷檔分析用）。"""
        p = DATA / "_runs" / self.collector / f"{self.started:%Y-%m}.jsonl"
        append_jsonl(p, [{
            "v": 1, "collector": self.collector, "trigger": self.trigger, "run_id": self.run_id,
            "cron": self.cron, "sched_slot_utc": iso(self.sched_slot),
            "run_created_utc": iso(self.run_created), "started_utc": iso(self.started),
            "finished_utc": iso(utcnow()), "meta_errors": self.meta_errors, **summary,
        }])
        return p


def log(level: str, msg: str) -> None:
    """GitHub Actions 註解格式；本地亦可讀。"""
    prefix = {"error": "::error::", "warning": "::warning::"}.get(level, "")
    print(f"{prefix}[{iso(utcnow())}] {msg}", flush=True)
