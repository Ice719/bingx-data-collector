"""K 線回補 + 歷史深度實測（V9）。不排程，需要時手動跑。

用法：
  # V9：量測各標的、各時框最早可取到的 K 線（二分搜尋），結果寫 data/klines/_depth_probe/{日期}.jsonl
  python3 scripts/backfill_klines.py probe --symbols BTC-USDT,NCSINASDAQ1002USD-USDT --intervals 1m,1h,1d

  # V9 下半：demo 環境（VST）合約清單 vs 正式環境，寫 data/klines/_depth_probe/demo_contracts_{日期}.json
  python3 scripts/backfill_klines.py demo-contracts

  # 回補：往回翻頁到 --since 或交易所沒有更舊資料為止 → data/klines/{symbol}/{interval}.jsonl（以 time 去重 append）
  python3 scripts/backfill_klines.py backfill --symbol BTC-USDT --interval 4h [--since 2024-01-01]

端點語意（2026-12-02 實測）：v3 klines 帶 endTime 時回傳「≤ endTime 的最後 limit 根」，新到舊；
單帶 startTime 時只回 startTime 之後的一小段；超出保留範圍回空陣列。
probe 把「endTime=t, limit=5 是否非空」當作單調函數做二分搜尋（limit=1 有少回一根的怪癖）。前提是保留範圍內沒有大段空洞；
找到邊界後會在邊界後 +1 天、+30 天各抽查一次，抽查失敗就標 monotonic_check=false，不假裝準確。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc.client import BASE_URL, DEMO_BASE_URL, BingXAPIError, Client  # noqa: E402
from bdc.store import DATA, append_jsonl, iso, log, ms_to_iso, read_jsonl, utcnow  # noqa: E402

INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
               "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000,
               "12h": 43_200_000, "1d": 86_400_000, "1w": 604_800_000}
DAY = 86_400_000
FLOOR_MS = int(datetime(2016, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _exists_at_or_before(c: Client, sym: str, itv: str, t: int) -> bool:
    # 實測怪癖：endTime + limit=1 會少回一根（endTime=now、limit=1 回 0 根；limit=2 回 1 根），故用 limit=5。
    return bool(c.klines(sym, itv, end_ms=t, limit=5))


def _earliest_in(c: Client, sym: str, itv: str, lo: int, hi: int) -> int:
    """已知 (lo, hi] 內有資料、≤lo 沒有：往回翻頁取得精確最早一根。"""
    end, earliest = hi, None
    for _ in range(5):
        page = c.klines(sym, itv, end_ms=end, limit=1000)
        if not page:
            break
        earliest = int(page[0]["time"])
        if earliest <= lo or len(page) < 2:
            break
        end = earliest - 1
    return earliest if earliest is not None else hi


def probe_one(c: Client, sym: str, itv: str) -> dict:
    now = int(utcnow().timestamp() * 1000)
    res = {"v": 1, "kind": "depth_probe", "symbol": sym, "interval": itv, "probed_utc": iso(utcnow())}
    try:
        if not _exists_at_or_before(c, sym, itv, now):
            return {**res, "ok": True, "earliest_utc": None, "note": "no data at all"}
        lo, hi = FLOOR_MS, now  # 不變式：f(lo)=False（假設），f(hi)=True
        if _exists_at_or_before(c, sym, itv, lo):
            hi = lo
        resolution = max(DAY, INTERVAL_MS[itv])
        n_calls = 2
        while hi - lo > resolution:
            mid = (lo + hi) // 2
            n_calls += 1
            if _exists_at_or_before(c, sym, itv, mid):
                hi = mid
            else:
                lo = mid
        earliest_ms = _earliest_in(c, sym, itv, lo, hi)
        checks = []
        for off in (DAY, 30 * DAY):
            t = earliest_ms + off
            if t < now:
                checks.append(_exists_at_or_before(c, sym, itv, t))
                # 抽查「該時點附近一個窗口內」確實有資料（而非只是 ≤t 的最舊一根）
                win = c.klines(sym, itv, end_ms=t, limit=5)
                checks.append(bool(win) and int(win[-1]["time"]) >= t - max(5 * INTERVAL_MS[itv], DAY))
        span_days = (now - earliest_ms) / DAY
        return {**res, "ok": True, "earliest_ms": earliest_ms, "earliest_utc": ms_to_iso(earliest_ms),
                "span_days": round(span_days, 1), "approx_bars": int((now - earliest_ms) / INTERVAL_MS[itv]),
                "resolution": "exact (paged within final window)", "n_calls": n_calls + len(checks),
                "monotonic_check": all(checks) if checks else None}
    except BingXAPIError as exc:
        return {**res, "ok": False, "error": exc.as_dict()}


def cmd_probe(a) -> int:
    c = Client(min_interval_s=a.pace_s, retries=4)
    out = DATA / "klines" / "_depth_probe" / f"{utcnow():%Y-%m-%d}.jsonl"
    fails = 0
    for sym in a.symbols.split(","):
        for itv in a.intervals.split(","):
            r = probe_one(c, sym, itv)
            append_jsonl(out, [r])
            fails += not r["ok"]
            log("info" if r["ok"] else "error",
                f"{sym:28s} {itv:>4s} earliest={r.get('earliest_utc')} span_d={r.get('span_days')} "
                f"bars≈{r.get('approx_bars')} mono={r.get('monotonic_check')} err={r.get('error')}")
    print(f"→ {out}")
    return 1 if fails else 0


def cmd_demo_contracts(a) -> int:
    rec = {"v": 1, "probed_utc": iso(utcnow())}
    try:
        prod = {x["symbol"] for x in Client(BASE_URL).contracts()}
        rec["prod_n"] = len(prod)
    except BingXAPIError as exc:
        rec["prod_error"] = exc.as_dict()
        prod = set()
    try:
        demo_list = Client(DEMO_BASE_URL).contracts()
        demo = {x["symbol"] for x in demo_list}
        rec.update({"demo_n": len(demo), "demo_base": DEMO_BASE_URL,
                    "demo_us_stock_perps": sorted(s for s in demo if s.startswith("NCS")),
                    "prod_only_n": len(prod - demo), "demo_only": sorted(demo - prod),
                    "watch_check": {s: s in demo for s in a.check.split(",")}})
    except BingXAPIError as exc:
        rec["demo_error"] = exc.as_dict()
    out = DATA / "klines" / "_depth_probe" / f"demo_contracts_{utcnow():%Y-%m-%d}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    log("info", f"prod={rec.get('prod_n')} demo={rec.get('demo_n')} demo_NCS={len(rec.get('demo_us_stock_perps', []))} "
                f"check={rec.get('watch_check')} err={rec.get('demo_error') or rec.get('prod_error')}")
    print(f"→ {out}")
    return 0 if "demo_error" not in rec and "prod_error" not in rec else 1


def cmd_backfill(a) -> int:
    c = Client(min_interval_s=a.pace_s)
    path = DATA / "klines" / a.symbol / f"{a.interval}.jsonl"
    known = {int(r["time"]) for r in read_jsonl(path)}
    since = int(datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc).timestamp() * 1000) if a.since else None
    end = None
    added = pages = 0
    reason = "max_pages"
    try:
        while pages < a.max_pages:
            page = c.klines(a.symbol, a.interval, end_ms=end, limit=1000)
            pages += 1
            if not page:
                reason = "endpoint_exhausted"
                break
            fetched = iso(utcnow())
            rows = [{"time": int(k["time"]), "utc": ms_to_iso(k["time"]), "open": float(k["open"]),
                     "high": float(k["high"]), "low": float(k["low"]), "close": float(k["close"]),
                     "volume": float(k["volume"]), "fetched_utc": fetched}
                    for k in page if int(k["time"]) not in known]
            known.update(r["time"] for r in rows)
            append_jsonl(path, rows)
            added += len(rows)
            oldest = int(page[0]["time"])
            if since and oldest <= since:
                reason = "reached_since"
                break
            end = oldest - 1
    except BingXAPIError as exc:
        log("error", f"中斷於第 {pages} 頁（已寫入 {added} 根）：{exc}")
        return 1
    # 最後一根可能未收盤：標記出來，讓讀取端自行排除
    log("info", f"{a.symbol} {a.interval}: +{added} 根，{pages} 頁，停止原因={reason} → {path}"
                f"（注意：最新一根可能尚未收盤）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pace-s", type=float, default=1.0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("--symbols", default="BTC-USDT,ETH-USDT,SOL-USDT")
    p.add_argument("--intervals", default="1m,5m,15m,1h,4h,1d")
    d = sub.add_parser("demo-contracts")
    d.add_argument("--check", default="BTC-USDT,ETH-USDT,SOL-USDT,NCSINASDAQ1002USD-USDT,NCSISP5002USD-USDT")
    b = sub.add_parser("backfill")
    b.add_argument("--symbol", required=True)
    b.add_argument("--interval", required=True, choices=sorted(INTERVAL_MS))
    b.add_argument("--since")
    b.add_argument("--max-pages", type=int, default=500)
    a = ap.parse_args()
    return {"probe": cmd_probe, "demo-contracts": cmd_demo_contracts, "backfill": cmd_backfill}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
