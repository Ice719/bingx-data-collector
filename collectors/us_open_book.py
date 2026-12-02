"""美股開盤時段盤口錄製（每個美股交易日一次長任務）→ data/book/{symbol}/{ET日期}.jsonl

S-ORB1 價差量測的唯一輸入。視窗：09:20 ET（開盤前 10 分鐘）起，持續 90 分鐘，
每 10 秒對 watchlist 每檔抓一次 bookTicker（最佳買賣價與量）。

排程與夏令時間：
GitHub cron 只能寫 UTC，所以設兩個 cron（12:55 UTC 對應 EDT、13:55 UTC 對應 EST），
各提早約 25 分鐘起跑、程式內睡到 09:20 ET。啟動時判斷今天紐約的 UTC 偏移：
不屬於今天的那個 cron（「DST 雙胞胎」）寫一行 run log 說明後正常結束；這是預期行為，不是靜默跳過。

顯式失敗原則：
- 每檔每 tick 一定寫一行：ok=true 有報價，ok=false 附錯誤。
- 落後排程而跳過的 tick 寫 kind=tick_skipped。
- 晚啟動（超過 09:20 ET）→ 整場標 degraded（late_start_s）；整個視窗都錯過 → missed_window，結束碼 1。
- 收尾時逐檔統計：沒有任何成功報價 = no_quotes；lastUpdateId 全場不變 = quote_frozen。
  這兩種是 V2（交易時段）的直接證據，照實寫進 data/book/_sessions.jsonl。
- 未處理美股休市日曆：休市日照跑，交給資料本身呈現（例如 quote_frozen 或價差異常）。
"""
from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import DATA, REPO_ROOT, RunMeta, append_jsonl, iso, log, utcnow  # noqa: E402

ET = ZoneInfo("America/New_York")
# cron 字串 → 該 cron 是為哪個紐約 UTC 偏移（小時）設計的
CRON_FOR_OFFSET = {"55 12 * * 1-5": -4, "55 13 * * 1-5": -5}


def et_offset_hours(day_utc: datetime) -> int:
    return int(day_utc.astimezone(ET).utcoffset().total_seconds() // 3600)


def window_for(now_utc: datetime, lead_min: int, duration_min: int) -> tuple[datetime, datetime]:
    et_now = now_utc.astimezone(ET)
    open_et = et_now.replace(hour=9, minute=30, second=0, microsecond=0)
    start = (open_et - timedelta(minutes=lead_min)).astimezone(timezone.utc)
    return start, start + timedelta(minutes=duration_min)


def commit_partial(msg: str) -> None:
    if os.environ.get("BDC_COMMIT") != "1":
        return
    r = subprocess.run(["bash", str(REPO_ROOT / "scripts" / "commit_push.sh"), msg],
                       capture_output=True, text=True)
    log("info" if r.returncode == 0 else "warning", f"partial commit rc={r.returncode} {r.stdout[-300:]} {r.stderr[-300:]}")


def fetch_row(client: Client, sym: str, sched_tick: datetime, tick_idx: int, session: dict) -> dict:
    base = {"v": 1, "kind": "quote", "symbol": sym, "tick_idx": tick_idx, "sched_tick_utc": iso(sched_tick),
            "session_et_date": session["et_date"], "run_id": session["run_id"],
            "session_degraded": session["degraded"]}
    try:
        bt = client.book_ticker(sym)
        fetched = utcnow()
        bid, ask = float(bt["bid_price"]), float(bt["ask_price"])
        mid = (bid + ask) / 2 if bid > 0 and ask > 0 else None
        return {**base, "ok": True, "fetched_utc": iso(fetched),
                "lag_ms": int((fetched - sched_tick).total_seconds() * 1000),
                "bid": bid, "bid_qty": float(bt["bid_qty"]), "ask": ask, "ask_qty": float(bt["ask_qty"]),
                "mid": mid, "spread_bps": round((ask - bid) / mid * 1e4, 4) if mid else None,
                "exch_ts": bt.get("time"), "last_update_id": bt.get("lastUpdateId"), "error": None}
    except (BingXAPIError, KeyError, TypeError, ValueError) as exc:
        fetched = utcnow()
        err = exc.as_dict() if isinstance(exc, BingXAPIError) else {"msg": repr(exc)[:300]}
        return {**base, "ok": False, "fetched_utc": iso(fetched),
                "lag_ms": int((fetched - sched_tick).total_seconds() * 1000), "error": err}


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["ok"]]
    spreads = sorted(r["spread_bps"] for r in ok if r.get("spread_bps") is not None)
    upd = {r.get("last_update_id") for r in ok}
    out = {"n_rows": len(rows), "n_ok": len(ok), "n_fail": len(rows) - len(ok),
           "distinct_update_ids": len(upd), "no_quotes": not ok,
           "quote_frozen": bool(ok) and len(upd) <= 1}
    if spreads:
        out.update({"spread_bps_median": round(statistics.median(spreads), 4),
                    "spread_bps_p90": round(spreads[min(len(spreads) - 1, int(0.9 * len(spreads)))], 4),
                    "spread_bps_max": spreads[-1]})
    errs = [r["error"]["msg"][:120] for r in rows if not r["ok"]]
    if errs:
        out["first_error"] = errs[0]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="立即開始（手動觸發/測試），不等 09:20 ET")
    ap.add_argument("--duration-min", type=float, default=90)
    ap.add_argument("--lead-min", type=int, default=10)
    ap.add_argument("--interval-s", type=float, default=10)
    ap.add_argument("--pace-s", type=float, default=1.0, help="請求最小間隔（bookTicker 約 1 req/s/IP）")
    ap.add_argument("--commit-every-min", type=float, default=15)
    args = ap.parse_args()

    meta = RunMeta("us_open_book", None)
    symbols = WATCHLIST["us_open_book"]
    now = utcnow()
    session_flags: list[str] = list(meta.meta_errors)

    if args.now:
        start = now
        end = start + timedelta(minutes=args.duration_min)
        mode = "immediate"
    else:
        intended = CRON_FOR_OFFSET.get(meta.cron or "")
        today_off = et_offset_hours(now)
        if meta.trigger == "schedule" and intended is not None and intended != today_off:
            log("info", f"DST 雙胞胎 cron（{meta.cron} 為 UTC{intended} 設計，今天紐約是 UTC{today_off}）→ 本次不錄，正常結束")
            meta.write_run_log({"status": "skipped_dst_twin", "et_offset_today": today_off})
            return 0
        start, end = window_for(now, args.lead_min, int(args.duration_min))
        mode = "scheduled_window"
        if now >= end:
            log("error", f"整個視窗已錯過（start={iso(start)} end={iso(end)} now={iso(now)}）")
            meta.write_run_log({"status": "missed_window", "window_start_utc": iso(start), "window_end_utc": iso(end)})
            append_jsonl(DATA / "book" / "_sessions.jsonl", [{"v": 1, "status": "missed_window", "run_id": meta.run_id,
                         "window_start_utc": iso(start), "window_end_utc": iso(end), "checked_utc": iso(now)}])
            return 1
        if now > start:
            late = (now - start).total_seconds()
            session_flags.append(f"late_start_s={int(late)}")
            log("warning", f"晚啟動 {late:.0f}s，從現在開始錄到 {iso(end)}")
            start = now
        else:
            wait = (start - now).total_seconds()
            log("info", f"等待 {wait:.0f}s 至 {iso(start)}（09:{30 - args.lead_min:02d} ET）")
            time.sleep(wait)

    et_date = start.astimezone(ET).date().isoformat()
    session = {"et_date": et_date, "run_id": meta.run_id, "degraded": bool(session_flags)}
    client = Client(min_interval_s=args.pace_s, timeout=8, retries=0)
    per_symbol: dict[str, list[dict]] = {s: [] for s in symbols}
    skipped = 0
    tick = 0
    last_commit = time.monotonic()
    log("info", f"開始錄製 mode={mode} {iso(start)} → {iso(end)}，{len(symbols)} 檔，每 {args.interval_s}s")

    while True:
        sched_tick = start + timedelta(seconds=tick * args.interval_s)
        if sched_tick >= end:
            break
        rows = [fetch_row(client, s, sched_tick, tick, session) for s in symbols]
        for r in rows:
            per_symbol[r["symbol"]].append(r)
            append_jsonl(DATA / "book" / r["symbol"] / f"{et_date}.jsonl", [r])
        n_bad = sum(not r["ok"] for r in rows)
        if n_bad:
            log("warning", f"tick {tick}: {n_bad}/{len(rows)} 失敗：{rows[[r['ok'] for r in rows].index(False)]['error']['msg'][:150]}")
        # 下一個 tick；若已落後，跳過的 tick 顯式記錄
        nxt = tick + 1
        now = utcnow()
        while start + timedelta(seconds=nxt * args.interval_s) < now - timedelta(seconds=args.interval_s / 2):
            skipped_tick = start + timedelta(seconds=nxt * args.interval_s)
            if skipped_tick >= end:
                break
            for s in symbols:
                append_jsonl(DATA / "book" / s / f"{et_date}.jsonl", [{"v": 1, "kind": "tick_skipped", "symbol": s,
                             "tick_idx": nxt, "sched_tick_utc": iso(skipped_tick), "run_id": meta.run_id,
                             "reason": "behind_schedule"}])
            skipped += 1
            nxt += 1
        tick = nxt
        wake = start + timedelta(seconds=tick * args.interval_s)
        sleep_s = (wake - utcnow()).total_seconds()
        if sleep_s > 0:
            time.sleep(sleep_s)
        if args.commit_every_min and time.monotonic() - last_commit > args.commit_every_min * 60:
            commit_partial(f"book: partial {et_date} tick {tick}")
            last_commit = time.monotonic()

    sums = {s: summarize(r) for s, r in per_symbol.items()}
    findings = [f"{s}: no_quotes" for s, v in sums.items() if v["no_quotes"]] + \
               [f"{s}: quote_frozen" for s, v in sums.items() if v["quote_frozen"]]
    session_row = {"v": 1, "status": "completed", "mode": mode, "run_id": meta.run_id, "trigger": meta.trigger,
                   "session_et_date": et_date, "start_utc": iso(start), "end_utc": iso(end),
                   "finished_utc": iso(utcnow()), "interval_s": args.interval_s, "ticks_planned": tick,
                   "ticks_skipped": skipped, "degraded": bool(session_flags), "degraded_reasons": session_flags,
                   "findings": findings, "per_symbol": sums}
    append_jsonl(DATA / "book" / "_sessions.jsonl", [session_row])
    meta.write_run_log({k: v for k, v in session_row.items() if k not in ("v",)})
    for s, v in sums.items():
        log("info" if v["n_fail"] == 0 else "error", f"{s}: {v}")
    if findings:
        log("warning", f"V2 相關發現：{findings}")
    # 紅燈門檻：任一檔完全沒報價，或失敗率 > 5%。零星失敗已逐行記錄於資料檔與 ::warning::。
    bad = [s for s, v in sums.items() if v["no_quotes"] or (v["n_rows"] and v["n_fail"] / v["n_rows"] > 0.05)]
    if bad:
        log("error", f"失敗率超標或無報價：{bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
