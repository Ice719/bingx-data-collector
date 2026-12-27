"""collector-health：每日一次，判定「收集器本身壞了沒」。紅燈與告警信只從這裡發出，每天最多一輪。

檢查項（閾值見 CHECKS，數字改這裡）：
- oi（長跑式）：每檔最新成功列的新鮮度；24h 錯誤率；24h 排程 run 數 ≥10 **且** 每檔 24h 成功樣本 ≥200（雙門檻）。
- funding：每檔最新成功快照的新鮮度；歷史紀錄最新結算時間的新鮮度。
- us_open_book：最近一場錄製（data/book_depth/_sessions.jsonl）的新鮮度與各檔失敗率。
- funding_tripwire（CC1b）：最近一次每日計算的新鮮度；絆線已觸發但 TG 未送出（alert_pending_no_tg）→ 紅燈（告警不可靜默）。
- alt_book：最近一次採樣（data/alt_book/_sessions.jsonl）的新鮮度、過去 24h 採樣次數、24h 失敗率。
- crash：過去 24h 收集器崩潰次數（data/_errors/*/ 中 kind=crash 或 timeout_kill——run.sh 硬性超時 kill，2026-12-27 起）。
故障演練列（simulated=true）不計入錯誤率。

輸出：
- data/_health/{YYYY-MM}.jsonl 一行報告（--as-of 演練模式不寫，只印）
- $GITHUB_STEP_SUMMARY markdown 表
- 任一檢查不過 → exit 1（這是整個 repo 唯一會亮紅燈的地方）

--as-of ISO 時間：以指定時刻為「現在」做判定，用來演練「資料過期 → 紅燈」，不動任何資料。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.store import DATA, append_jsonl, iso, read_jsonl, utcnow  # noqa: E402

CHECKS = {
    # OI 長跑式（2026-12-02 起）：每 2h 一個 run、run 結束才 commit → repo 內最新樣本最多約 2h + cron 延遲
    "oi_max_age_min": 180,
    "oi_max_error_rate_24h": 0.10,
    "oi_min_runs_24h": 10,         # 排程 run 理論 12 次/天
    "oi_min_samples_24h": 200,     # 每檔成功樣本理論 288 個/天
    "funding_snapshot_max_age_h": 10,
    "funding_history_max_age_h": 12,
    "book_max_session_age_h": 96,  # 週末/假日 + 週一延遲
    "book_max_fail_rate": 0.05,
    "alt_book_max_session_age_h": 8,     # 4 個 UTC 時點，最大間隔 7h
    "alt_book_min_sessions_24h": 3,      # 理論 4 次/天；容忍漏 1 次
    "alt_book_max_fail_rate_24h": 0.05,
    "tripwire_max_age_h": 30,
    "max_crashes_24h": 3,
}


def _ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _days(now: datetime, n: int) -> list[str]:
    return [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def _months(now: datetime) -> list[str]:
    return sorted({now.strftime("%Y-%m"), (now - timedelta(days=32)).strftime("%Y-%m")})


def check_oi(now: datetime) -> list[dict]:
    out = []
    since = now - timedelta(hours=24)
    for sym in WATCHLIST["oi"]:
        rows = []
        for d in _days(now, 2):
            rows += read_jsonl(DATA / "oi" / sym / f"{d}.jsonl")
        for r in rows:  # slot_skipped 列沒有 fetched_utc，用 checked_utc
            r["_t"] = _ts(r.get("fetched_utc") or r.get("checked_utc"))
        rows = [r for r in rows if not r.get("simulated") and r["_t"] and r["_t"] <= now]
        ok = [r for r in rows if r["ok"]]
        latest = max((r["_t"] for r in ok), default=None)
        age_min = (now - latest).total_seconds() / 60 if latest else None
        day = [r for r in rows if r["_t"] >= since]
        n_ok_day = sum(r["ok"] for r in day)
        err = (sum(not r["ok"] for r in day) / len(day)) if day else None
        out.append({"check": f"oi.{sym}.freshness", "value": round(age_min, 1) if age_min is not None else None,
                    "limit": CHECKS["oi_max_age_min"], "unit": "min",
                    "pass": age_min is not None and age_min <= CHECKS["oi_max_age_min"]})
        out.append({"check": f"oi.{sym}.error_rate_24h", "value": round(err, 4) if err is not None else None,
                    "limit": CHECKS["oi_max_error_rate_24h"], "n": len(day),
                    "pass": err is not None and err <= CHECKS["oi_max_error_rate_24h"]})
        out.append({"check": f"oi.{sym}.samples_24h", "value": n_ok_day, "limit": CHECKS["oi_min_samples_24h"],
                    "note": "理論 288", "pass": n_ok_day >= CHECKS["oi_min_samples_24h"]})
    runs = []
    for m in _months(now):
        runs += read_jsonl(DATA / "_runs" / "oi_snapshot" / f"{m}.jsonl")
    n_sched = sum(1 for r in runs if r.get("trigger") in ("schedule", "launchd", "vm") and since <= _ts(r["started_utc"]) <= now)
    out.append({"check": "oi.scheduled_runs_24h", "value": n_sched, "limit": CHECKS["oi_min_runs_24h"],
                "note": "理論 12（每 2h）", "pass": n_sched >= CHECKS["oi_min_runs_24h"]})
    return out


def check_funding(now: datetime) -> list[dict]:
    out = []
    for sym in WATCHLIST["funding"]:
        snaps = []
        for m in _months(now):
            snaps += read_jsonl(DATA / "funding" / sym / "snapshots" / f"{m}.jsonl")
        ok = [_ts(r["fetched_utc"]) for r in snaps if r["ok"] and not r.get("simulated") and _ts(r["fetched_utc"]) <= now]
        age_h = (now - max(ok)).total_seconds() / 3600 if ok else None
        out.append({"check": f"funding.{sym}.snapshot_freshness", "value": round(age_h, 2) if age_h is not None else None,
                    "limit": CHECKS["funding_snapshot_max_age_h"], "unit": "h",
                    "pass": age_h is not None and age_h <= CHECKS["funding_snapshot_max_age_h"]})
        hist = read_jsonl(DATA / "funding" / sym / "history.jsonl")
        times = [r["fundingTime"] for r in hist if r["fundingTime"] / 1000 <= now.timestamp()]
        h_age = (now.timestamp() - max(times) / 1000) / 3600 if times else None
        out.append({"check": f"funding.{sym}.history_freshness", "value": round(h_age, 2) if h_age is not None else None,
                    "limit": CHECKS["funding_history_max_age_h"], "unit": "h",
                    "pass": h_age is not None and h_age <= CHECKS["funding_history_max_age_h"]})
    return out


def check_book(now: datetime) -> list[dict]:
    sessions = [r for r in read_jsonl(DATA / "book_depth" / "_sessions.jsonl")
                if r.get("status") == "completed" and not r.get("simulated") and _ts(r["finished_utc"]) <= now]
    if not sessions:
        return [{"check": "book.last_session_freshness", "value": None, "limit": CHECKS["book_max_session_age_h"],
                 "pass": False, "note": "no completed session"}]
    last = max(sessions, key=lambda r: r["finished_utc"])
    age_h = (now - _ts(last["finished_utc"])).total_seconds() / 3600
    out = [{"check": "book.last_session_freshness", "value": round(age_h, 1), "unit": "h",
            "limit": CHECKS["book_max_session_age_h"], "session": last["session_et_date"], "mode": last["mode"],
            "pass": age_h <= CHECKS["book_max_session_age_h"]}]
    for sym, v in last["per_symbol"].items():
        rate = v["n_fail"] / v["n_rows"] if v["n_rows"] else 1.0
        out.append({"check": f"book.{sym}.fail_rate_last_session", "value": round(rate, 4),
                    "limit": CHECKS["book_max_fail_rate"], "pass": rate <= CHECKS["book_max_fail_rate"]})
    return out


def check_alt_book(now: datetime) -> list[dict]:
    ss = [r for r in read_jsonl(DATA / "alt_book" / "_sessions.jsonl")
          if r.get("status") == "completed" and not r.get("simulated") and _ts(r["finished_utc"]) <= now]
    if not (DATA / "alt_book" / "_sessions.jsonl").exists():
        # 啟用前（sched.py 需 fly deploy 才生效）不判；第一次採樣後起全部檢查生效
        return [{"check": "alt_book.not_started", "value": None, "pass": True, "note": "no _sessions.jsonl yet (pending deploy)"}]
    if not ss:
        return [{"check": "alt_book.last_session_freshness", "value": None, "limit": CHECKS["alt_book_max_session_age_h"],
                 "pass": False, "note": "no completed session"}]
    last = max(ss, key=lambda r: r["finished_utc"])
    age_h = (now - _ts(last["finished_utc"])).total_seconds() / 3600
    day = [r for r in ss if _ts(r["finished_utc"]) >= now - timedelta(hours=24)]
    n, bad = sum(r["n_symbols"] for r in day), sum(r["n_fail"] for r in day)
    rate = bad / n if n else 1.0
    return [{"check": "alt_book.last_session_freshness", "value": round(age_h, 2), "unit": "h", "slot": last["slot"],
             "limit": CHECKS["alt_book_max_session_age_h"], "pass": age_h <= CHECKS["alt_book_max_session_age_h"]},
            {"check": "alt_book.sessions_24h", "value": len(day), "limit": CHECKS["alt_book_min_sessions_24h"],
             "pass": len(day) >= CHECKS["alt_book_min_sessions_24h"]},
            {"check": "alt_book.fail_rate_24h", "value": round(rate, 4), "limit": CHECKS["alt_book_max_fail_rate_24h"],
             "pass": rate <= CHECKS["alt_book_max_fail_rate_24h"]}]


def check_tripwire(now: datetime) -> list[dict]:
    sp = DATA / "funding_tripwire" / "state.json"
    if not sp.exists():
        return [{"check": "tripwire.not_started", "value": None, "pass": True, "note": "no state yet (pending deploy)"}]
    st = json.loads(sp.read_text())
    rows = read_jsonl(DATA / "funding_tripwire" / "daily.jsonl")
    last = max((_ts(r["checked_utc"]) for r in rows), default=None)
    age = (now - last).total_seconds() / 3600 if last else None
    return [{"check": "tripwire.freshness", "value": round(age, 1) if age is not None else None, "unit": "h",
             "limit": CHECKS["tripwire_max_age_h"], "pass": age is not None and age <= CHECKS["tripwire_max_age_h"]},
            {"check": "tripwire.cc1b_alert_delivered", "value": st.get("status", "not_fired"),
             "pass": st.get("status") != "alert_pending_no_tg",
             "note": "CC1b 已觸發但 TG 未設定：設 fly secrets TG_BOT_TOKEN/TG_CHAT_ID 或手動確認" if st.get("status") == "alert_pending_no_tg" else ""}]


def check_crashes(now: datetime) -> list[dict]:
    since = now - timedelta(hours=24)
    n = 0
    for c in ("oi_snapshot", "funding", "us_open_book", "alt_book", "funding_tripwire"):
        for m in _months(now):
            n += sum(1 for r in read_jsonl(DATA / "_errors" / c / f"{m}.jsonl")
                     if r.get("kind") in ("crash", "timeout_kill") and not r.get("simulated")
                     and since <= _ts(r["recorded_utc"]) <= now)
    return [{"check": "collectors.crashes_24h", "value": n, "limit": CHECKS["max_crashes_24h"],
             "pass": n <= CHECKS["max_crashes_24h"]}]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", help="以此 ISO 時刻為現在（演練過期資料用；不寫報告檔）")
    a = ap.parse_args()
    real_now = utcnow()
    now = _ts(a.as_of) if a.as_of else real_now
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    results = []
    for fn in (check_oi, check_funding, check_book, check_alt_book, check_tripwire, check_crashes):
        try:
            results += fn(now)
        except Exception as exc:  # noqa: BLE001 — 健康檢查自己壞了也必須紅燈
            results.append({"check": f"{fn.__name__}.exception", "value": repr(exc)[:300], "pass": False})
    failed = [r for r in results if not r["pass"]]
    report = {"v": 1, "checked_utc": iso(real_now), "as_of_utc": iso(now), "simulated_as_of": bool(a.as_of),
              "n_checks": len(results), "n_failed": len(failed), "failed": [r["check"] for r in failed],
              "thresholds": CHECKS, "results": results}
    if not a.as_of:
        append_jsonl(DATA / "_health" / f"{real_now:%Y-%m}.jsonl", [report])
    lines = [f"## collector-health {'(as-of drill ' + iso(now) + ')' if a.as_of else iso(now)}",
             f"**{len(results) - len(failed)}/{len(results)} pass**", "", "| check | value | limit | pass |", "|---|---|---|---|"]
    lines += [f"| {r['check']} | {r['value']} | {r.get('limit', '')} | {'✅' if r['pass'] else '❌'} |" for r in results]
    md = "\n".join(lines)
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(md + "\n")
    for r in failed:
        print(f"::error::health check failed: {r['check']} value={r['value']} limit={r.get('limit')}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
