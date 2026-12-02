"""K 線回補 + 歷史深度實測（V9）。不排程，需要時手動跑。

用法：
  # V9：量測各標的、各時框最早可取到的 K 線（二分搜尋），結果寫 data/klines/_depth_probe/{日期}.jsonl
  python3 scripts/backfill_klines.py probe --symbols BTC-USDT,NCSINASDAQ1002USD-USDT --intervals 1m,1h,1d

  # V9 下半：demo 環境（VST）合約清單 vs 正式環境，寫 data/klines/_depth_probe/demo_contracts_{日期}.json
  python3 scripts/backfill_klines.py demo-contracts

  # 全深度回補（需 requirements-backfill.txt：pandas+pyarrow）→ data/klines/{symbol}/{interval}.parquet + .meta.json
  # 往回翻到端點回空（重試 3 次確認）為止；可中斷續跑；未收盤最新一根排除。
  .venv/bin/python scripts/backfill_klines.py backfill --symbols BTC-USDT,ETH-USDT --intervals 4h,1m

端點語意（2026-12-02 實測）：v3 klines 帶 endTime 時**只回傳 [endTime − limit×週期, endTime] 窗口內**的 K，新到舊；
窗口落在休市缺口內就回空（即使更早有資料）→ 回補與 probe 都會往回跳最多 10 天才認定到底。limit 上限 1440。
單帶 startTime 時只回 startTime 之後的一小段；超出保留範圍回空陣列。
probe 把「endTime=t, limit=5 是否非空」當作單調函數做二分搜尋（limit=1 有少回一根的怪癖）。前提是保留範圍內沒有大段空洞；
找到邊界後會在邊界後 +1 天、+30 天各抽查一次，抽查失敗就標 monotonic_check=false，不假裝準確。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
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


MAX_LIMIT = 1440          # 實測 limit 上限（>1440 回 code 109400）
GAP_TOLERANCE_MS = 10 * DAY  # 空窗口最多往回跳這麼遠才認定「到底」（美股永續早期有週末/假日休市）


def _window_has_data(c: Client, sym: str, itv: str, t: int) -> int | None:
    """實測（2026-12-02）：klines 只回傳 [endTime − limit×週期, endTime] 窗口內的 K。
    窗口落在休市缺口內即回空——即使更早有資料。故空窗口要往回跳到 GAP_TOLERANCE_MS 才算沒資料。
    回傳窗口內（≤t）最新一根的時間，沒有則 None。另濾掉 time > t 的列（endTime 早於最舊一根時仍回那根的怪癖）。"""
    win = MAX_LIMIT * INTERVAL_MS[itv]
    end = t
    while end > t - GAP_TOLERANCE_MS - win:
        page = [k for k in c.klines(sym, itv, end_ms=end, limit=MAX_LIMIT) if int(k["time"]) <= end]
        if page:
            return int(page[-1]["time"])
        end -= win
    return None


def _exists_at_or_before(c: Client, sym: str, itv: str, t: int) -> bool:
    return _window_has_data(c, sym, itv, t) is not None


def _earliest_in(c: Client, sym: str, itv: str, lo: int, hi: int) -> int:
    """已知 (lo, hi] 內有資料、≤lo 沒有：往回翻頁取得精確最早一根。"""
    end, earliest = hi, None
    for _ in range(5):
        page = [k for k in c.klines(sym, itv, end_ms=end, limit=MAX_LIMIT) if int(k["time"]) <= end]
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
    out = Path(a.out) if a.out else DATA / "klines" / "_depth_probe" / f"{utcnow():%Y-%m-%d}.jsonl"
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


def _load_parquet(path: Path):
    import pandas as pd
    if path.exists():
        return pd.read_parquet(path)
    return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume", "fetched_ms"])


def _write_parquet(path: Path, frames: list, existing):
    """合併、去重（同 time 保留先抓到的）、排序後原子寫入。"""
    import pandas as pd
    df = pd.concat([existing, *frames], ignore_index=True) if frames else existing
    df = df.astype({"time": "int64", "open": "float64", "high": "float64", "low": "float64",
                    "close": "float64", "volume": "float64", "fetched_ms": "int64"})
    df = df.drop_duplicates("time", keep="first").sort_values("time").reset_index(drop=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False, compression="zstd")
    tmp.replace(path)
    return df


def backfill_one(sym: str, itv: str, pace_s: float, max_pages: int, checkpoint_every: int = 25) -> dict:
    """從最新往回翻到端點回空（重試 3 次確認）為止；可中斷續跑（meta.resume_end_ms）。

    - 未收盤的最新一根丟掉（time + 週期 > 抓取時刻）。
    - 每 checkpoint_every 頁寫一次 parquet + meta，中斷不丟進度。
    - 遇限流（100410）時把請求間隔 +0.25s（上限 3s），自適應放慢。
    """
    import pandas as pd
    step = INTERVAL_MS[itv]
    path = DATA / "klines" / sym / f"{itv}.parquet"
    meta_path = path.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    existing = _load_parquet(path)
    known_max = int(existing["time"].max()) if len(existing) else None

    c = Client(min_interval_s=pace_s, retries=5)
    now = int(utcnow().timestamp() * 1000)
    # 兩段：(1) 從現在往回補到已知最新；(2) 若上次沒到底，從 resume_end_ms 續翻到底。
    if known_max is None:
        segments = [(None, None)]
    else:
        segments = [(None, known_max)]
        if not meta.get("reached_floor"):
            resume = meta.get("resume_end_ms") or int(existing["time"].min()) - 1
            segments.append((resume, None))

    frames, pages, stop_reason, hits_seen, gap_hops_total = [], 0, "max_pages", 0, 0
    floor_reached = bool(meta.get("reached_floor"))
    resume_end = meta.get("resume_end_ms")
    try:
        for end_ms, stop_at in segments:
            end = end_ms
            while pages < max_pages:
                def fetch():
                    # 實測怪癖：endTime 落在最舊一根之前時，端點仍回傳那根（time > endTime）。
                    # 濾掉 > endTime 的列；濾完為空即視為到底，避免原地打轉。
                    # 網路層錯誤（DNS/連線，2026-12-02 本機實際發生約 2 分鐘）：等 60s 再試，最多 10 次。
                    for outage in range(11):
                        try:
                            pg = c.klines(sym, itv, end_ms=end, limit=MAX_LIMIT)
                            break
                        except BingXAPIError as exc:
                            if exc.code is not None or exc.http_status is not None or outage == 10:
                                raise
                            log("warning", f"{sym} {itv}: 網路錯誤，60s 後重試（{outage + 1}/10）：{exc}")
                            time.sleep(60)
                    return [k for k in pg if end is None or int(k["time"]) <= end]
                page = fetch()
                pages += 1
                retries = 0
                while not page and retries < 3:
                    time.sleep(2.0 * (retries + 1))
                    page = fetch()
                    retries += 1
                    pages += 1
                # 仍為空：可能是窗口落在休市缺口內（端點只回 [end − limit×週期, end]）。往回跳過缺口再試。
                hops = 0
                win = MAX_LIMIT * step
                while not page and end is not None and hops * win < GAP_TOLERANCE_MS:
                    end -= win
                    hops += 1
                    page = fetch()
                    pages += 1
                if page and hops:
                    gap_hops_total += hops
                    log("info", f"{sym} {itv}: 跳過休市缺口 {hops} 個窗口，續於 {ms_to_iso(int(page[-1]['time']))}")
                if c.rate_limit_hits > hits_seen:
                    hits_seen = c.rate_limit_hits
                    c.min_interval_s = min(3.0, c.min_interval_s + 0.25)
                    log("warning", f"{sym} {itv}: 限流 {hits_seen} 次，請求間隔調為 {c.min_interval_s:.2f}s")
                if not page:
                    if stop_at is None:
                        floor_reached = True
                        stop_reason = (f"endpoint_exhausted(confirmed_after_{retries}_retries,"
                                       f"_no_data_within_{GAP_TOLERANCE_MS // DAY}d_before)")
                        resume_end = None
                    break
                fetched = int(utcnow().timestamp() * 1000)
                rows = [{"time": int(k["time"]), "open": float(k["open"]), "high": float(k["high"]),
                         "low": float(k["low"]), "close": float(k["close"]), "volume": float(k["volume"]),
                         "fetched_ms": fetched} for k in page if int(k["time"]) + step <= fetched]
                frames.append(pd.DataFrame(rows))
                oldest = int(page[0]["time"])
                if stop_at is not None and oldest <= stop_at:
                    break
                end = oldest - 1
                if stop_at is None:
                    resume_end = end
                if pages % checkpoint_every == 0:
                    existing = _write_parquet(path, frames, existing)
                    frames = []
                    meta.update({"resume_end_ms": resume_end, "reached_floor": floor_reached})
                    meta_path.write_text(json.dumps(meta, indent=1))
                    log("info", f"{sym} {itv}: checkpoint {pages} 頁，{len(existing)} 根，最舊 {ms_to_iso(existing['time'].min())}")
    except BingXAPIError as exc:
        stop_reason = f"error: {exc}"
        log("error", f"{sym} {itv}: 第 {pages} 頁中斷：{exc}（進度已存，可續跑）")
    df = _write_parquet(path, frames, existing)
    diffs = df["time"].diff().dropna()
    gaps = diffs[diffs > step]
    meta.update({
        "symbol": sym, "interval": itv, "rows": int(len(df)),
        "earliest_utc": ms_to_iso(df["time"].min()) if len(df) else None,
        "latest_utc": ms_to_iso(df["time"].max()) if len(df) else None,
        "reached_floor": floor_reached, "resume_end_ms": resume_end,
        "last_run_utc": iso(utcnow()), "last_run_pages": pages, "last_stop_reason": stop_reason,
        "rate_limit_hits": c.rate_limit_hits, "gap_window_hops": gap_hops_total, "n_gaps": int(len(gaps)),
        "missing_bars_total": int(((gaps / step) - 1).sum()) if len(gaps) else 0,
        "largest_gap_bars": int(gaps.max() / step - 1) if len(gaps) else 0,
        "note": "最新一根未收盤者已排除；gaps = 相鄰兩根間隔 > 週期（停牌/交易所缺資料皆計入）",
    })
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    log("info" if stop_reason.startswith("endpoint") else "warning",
        f"{sym} {itv}: rows={meta['rows']} {meta['earliest_utc']} → {meta['latest_utc']} "
        f"floor={floor_reached} gaps={meta['n_gaps']} stop={stop_reason}")
    return meta


def cmd_backfill(a) -> int:
    bad = 0
    for itv in a.intervals.split(","):
        for sym in a.symbols.split(","):
            m = backfill_one(sym, itv, a.pace_s, a.max_pages)
            bad += not m["reached_floor"]
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pace-s", type=float, default=1.0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("--symbols", default="BTC-USDT,ETH-USDT,SOL-USDT")
    p.add_argument("--intervals", default="1m,5m,15m,1h,4h,1d")
    p.add_argument("--out", help="輸出 JSONL 路徑（retention-probe workflow 用 data/retention_probe.jsonl）")
    d = sub.add_parser("demo-contracts")
    d.add_argument("--check", default="BTC-USDT,ETH-USDT,SOL-USDT,NCSINASDAQ1002USD-USDT,NCSISP5002USD-USDT")
    b = sub.add_parser("backfill")
    b.add_argument("--symbols", required=True, help="逗號分隔")
    b.add_argument("--intervals", required=True, help="逗號分隔，例 4h,1m")
    b.add_argument("--max-pages", type=int, default=2000)
    a = ap.parse_args()
    return {"probe": cmd_probe, "demo-contracts": cmd_demo_contracts, "backfill": cmd_backfill}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
