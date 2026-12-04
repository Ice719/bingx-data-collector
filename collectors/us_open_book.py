"""美股開盤時段盤口錄製（每個美股交易日一次長任務）→ data/book/{symbol}/{ET日期}.jsonl

S-ORB1 價差量測的唯一輸入。視窗：09:20 ET（開盤前 10 分鐘）起，持續 90 分鐘，
每 10 秒對 watchlist 每檔抓一次前 10 檔盤口（depth），
並預算吃穿 $100/$500/$1000 名目的有效價差。v2 格式寫 data/book_depth/；v1（僅最佳檔）留在 data/book/ 不回溯。

排程與夏令時間：
GitHub cron 只能寫 UTC，所以設兩個 cron（12:55 UTC 對應 EDT、13:55 UTC 對應 EST），
各提早約 25 分鐘起跑、程式內睡到 09:20 ET。啟動時判斷今天紐約的 UTC 偏移：
不屬於今天的那個 cron（「DST 雙胞胎」）寫一行 run log 說明後正常結束；這是預期行為，不是靜默跳過。

顯式失敗原則：
- 每檔每 tick 一定寫一行：ok=true 有報價，ok=false 附錯誤。
- 落後排程而跳過的 tick 寫 kind=tick_skipped。
- 晚啟動（超過 09:20 ET）→ 整場標 degraded（late_start_s）；整個視窗都錯過 → missed_window。
- 所有失敗另寫 data/_errors/us_open_book/；一律 exit 0，紅燈由每日 collector-health 判定。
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
from bdc.store import DATA, REPO_ROOT, RunMeta, append_jsonl, iso, log, record_errors, run_guarded, utcnow  # noqa: E402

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


NOTIONALS = (100, 500, 1000)
DEPTH_LEVELS = 10
OUT = "book_depth"  # v2 格式（前 10 檔）起新目錄；舊的 data/book/（v1，僅最佳檔）保留不回溯


def vwap_fill(levels: list[list[float]], notional: float) -> float | None:
    """沿盤口吃到指定名目（USDT），回傳成交均價；深度不足回 None。"""
    remaining, qty = notional, 0.0
    for px, q in levels:
        take = min(remaining, px * q)
        qty += take / px
        remaining -= take
        if remaining <= 1e-9:
            return notional / qty
    return None


def effective_spreads(bids, asks) -> dict:
    """吃穿 $N 名目的有效價差 = (買進均價 − 賣出均價) / mid（bps）。即一次來回的盤口成本，不含手續費。"""
    out = {}
    if not bids or not asks:
        return {f"eff_spread_bps_{n}": None for n in NOTIONALS}
    mid = (bids[0][0] + asks[0][0]) / 2
    for n in NOTIONALS:
        buy, sell = vwap_fill(asks, n), vwap_fill(bids, n)
        out[f"eff_spread_bps_{n}"] = round((buy - sell) / mid * 1e4, 4) if buy and sell else None
    return out


def fetch_row(client: Client, sym: str, sched_tick: datetime, tick_idx: int, session: dict) -> dict:
    base = {"v": 2, "kind": "depth", "symbol": sym, "tick_idx": tick_idx, "sched_tick_utc": iso(sched_tick),
            "session_et_date": session["et_date"], "run_id": session["run_id"],
            "session_degraded": session["degraded"], "simulated": session["simulated"]}
    try:
        d = client.depth(sym, DEPTH_LEVELS)
        fetched = utcnow()
        bids, asks = d["bids"], d["asks"]
        bid, ask = bids[0][0], asks[0][0]
        mid = (bid + ask) / 2
        eff = effective_spreads(bids, asks)
        return {**base, "ok": True, "fetched_utc": iso(fetched),
                "lag_ms": int((fetched - sched_tick).total_seconds() * 1000),
                "exch_ts": d.get("T"), "bid": bid, "ask": ask, "mid": mid,
                "spread_bps": round((ask - bid) / mid * 1e4, 4),
                **eff,
                "depth_usd_bid": round(sum(p * q for p, q in bids), 2),
                "depth_usd_ask": round(sum(p * q for p, q in asks), 2),
                "insufficient_depth": [n for n in NOTIONALS if eff[f"eff_spread_bps_{n}"] is None],
                "bids": bids, "asks": asks, "error": None}
    except (BingXAPIError, KeyError, TypeError, ValueError, IndexError, ZeroDivisionError) as exc:
        fetched = utcnow()
        err = exc.as_dict() if isinstance(exc, BingXAPIError) else {"msg": repr(exc)[:300]}
        return {**base, "ok": False, "fetched_utc": iso(fetched),
                "lag_ms": int((fetched - sched_tick).total_seconds() * 1000), "error": err}


def _pct(xs: list[float], q: float):
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 4) if xs else None


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["ok"]]
    books = {(tuple(map(tuple, r["bids"][:3])), tuple(map(tuple, r["asks"][:3]))) for r in ok}
    out = {"n_rows": len(rows), "n_ok": len(ok), "n_fail": len(rows) - len(ok),
           "distinct_books_top3": len(books), "no_quotes": not ok,
           "quote_frozen": bool(ok) and len(books) <= 1}
    for key in ["spread_bps"] + [f"eff_spread_bps_{n}" for n in NOTIONALS]:
        xs = sorted(r[key] for r in ok if r.get(key) is not None)
        out[f"{key}_median"] = _pct(xs, 0.5)
        out[f"{key}_p90"] = _pct(xs, 0.9)
        out[f"{key}_n"] = len(xs)
    out["depth_usd_bid_median"] = _pct(sorted(r["depth_usd_bid"] for r in ok), 0.5)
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
    ap.add_argument("--pace-s", type=float, default=1.0, help="請求最小間隔（約 1 req/s/IP）")
    ap.add_argument("--commit-every-min", type=float, default=15)
    ap.add_argument("--max-wait-min", type=float, default=None,
                    help="launchd 用：距視窗開始超過此分鐘數即視為 DST 雙胞胎觸發，記錄後結束")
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
        if args.max_wait_min is not None and (start - now).total_seconds() > args.max_wait_min * 60:
            log("info", f"本機雙時段觸發：視窗 {iso(start)} 距現在 >{args.max_wait_min} 分鐘 → 這次是 DST 雙胞胎，正常結束")
            meta.write_run_log({"status": "skipped_dst_twin", "window_start_utc": iso(start)})
            return 0
        if now >= end:
            log("warning", f"整個視窗已錯過（start={iso(start)} end={iso(end)} now={iso(now)}）")
            record_errors("us_open_book", [{"kind": "missed_window", "window_start_utc": iso(start),
                                            "window_end_utc": iso(end), "error": {"msg": "workflow started after window end"}}])
            meta.write_run_log({"status": "missed_window", "window_start_utc": iso(start), "window_end_utc": iso(end)})
            append_jsonl(DATA / OUT / "_sessions.jsonl", [{"v": 1, "status": "missed_window", "run_id": meta.run_id,
                         "window_start_utc": iso(start), "window_end_utc": iso(end), "checked_utc": iso(now)}])
            return 0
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
    session = {"et_date": et_date, "run_id": meta.run_id, "degraded": bool(session_flags),
               "simulated": os.environ.get("BDC_SIMULATED") == "1"}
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
            append_jsonl(DATA / OUT / r["symbol"] / f"{et_date}.jsonl", [r])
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
                append_jsonl(DATA / OUT / s / f"{et_date}.jsonl", [{"v": 1, "kind": "tick_skipped", "symbol": s,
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
    fails = [r for rs in per_symbol.values() for r in rs if not r["ok"]]
    record_errors("us_open_book", [{"kind": "fetch", "symbol": r["symbol"], "sched_tick_utc": r["sched_tick_utc"],
                                    "error": r["error"]} for r in fails])
    session_row = {"v": 2, "status": "completed", "simulated": session["simulated"], "mode": mode, "run_id": meta.run_id, "trigger": meta.trigger,
                   "session_et_date": et_date, "start_utc": iso(start), "end_utc": iso(end),
                   "finished_utc": iso(utcnow()), "interval_s": args.interval_s, "ticks_planned": tick,
                   "ticks_skipped": skipped, "degraded": bool(session_flags), "degraded_reasons": session_flags,
                   "findings": findings, "per_symbol": sums}
    append_jsonl(DATA / OUT / "_sessions.jsonl", [session_row])
    meta.write_run_log({k: v for k, v in session_row.items() if k not in ("v",)})
    for s, v in sums.items():
        log("info" if v["n_fail"] == 0 else "warning", f"{s}: {v}")
    if findings:
        log("warning", f"V2 相關發現：{findings}")
    return 0

if __name__ == "__main__":
    sys.exit(run_guarded("us_open_book", main))
