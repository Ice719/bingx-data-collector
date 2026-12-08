"""OI 快照（長跑式：每 2 小時一個 run，run 內每 5 分鐘取樣）→ data/oi/{symbol}/{YYYY-MM-DD}.jsonl

為什麼長跑式：2026-12-02 實測 GitHub 的 */5 cron 註冊後 80+ 分鐘零觸發，高頻 cron 不可靠。
改由 cron "0 */2 * * *" 起一個 run，在 run 內自己對齊整 5 分鐘取樣、持續 2 小時、結束時一次 commit。
- sched_slot_utc = 該樣本的預定時刻（整 5 分鐘邊界）；fetched_utc = 實際取得時刻；lag_s = 兩者差。
- 新 run 從已記錄的最後預定時刻之後接續，不重複取樣；落後超過一個週期的 slot 寫 kind=slot_skipped。
- cron 本身仍可能延遲/漏跑 → run 與 run 之間會有缺口，由 collector-health 的「每日樣本數」門檻監控。

V8 實測（2026-12-02）：BingX 只提供 OI「當下快照」，沒有歷史端點，所以錯過的時點永遠補不回來。
主路徑：v3 全市場快照一次取回再過濾（1 個請求）。v3 失敗時改逐檔打 v2。
每個 symbol 每次執行一定寫一行：成功 ok=true；失敗 ok=false 並附 error（禁止靜默跳過）。
失敗同時寫進 data/_errors/oi_snapshot/；一律 exit 0。紅燈由每日 collector-health 判定。
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import (DATA, RunMeta, append_jsonl, iso, log, ms_to_iso, read_jsonl,  # noqa: E402
                       record_errors, run_guarded, utcnow)

PERIOD_S = 300
LATE_S = 60  # 晚於預定取樣時刻 60 秒以上 → degraded


def collect(client: Client, symbols: list[str], meta: RunMeta, slot: datetime) -> list[dict]:
    rows: list[dict] = []
    by_symbol: dict[str, dict] = {}
    v3_error: dict | None = None
    try:
        snap = client.open_interest_all()
        fetched = utcnow()
        by_symbol = {d.get("symbol"): {**d, "_fetched": fetched} for d in snap}
    except BingXAPIError as exc:
        v3_error = exc.as_dict()
        log("warning", f"v3 openInterest 全市場快照失敗，改逐檔 v2：{exc}")

    for sym in symbols:
        base = {"v": 1, "symbol": sym}
        d = by_symbol.get(sym)
        endpoint = "v3/quote/openInterest"
        err = None
        if d is None:
            endpoint = "v2/quote/openInterest"
            try:
                d = {**client.open_interest(sym), "_fetched": utcnow()}
            except BingXAPIError as exc:
                err = exc.as_dict()
                if v3_error is None:
                    err["note"] = "symbol absent from v3 all-market snapshot"
        if err is not None:
            fetched = utcnow()
            rows.append({**base, "ok": False, "endpoint": endpoint, "open_interest": None,
                         "oi_raw": None, "exch_ts": None, "exch_utc": None,
                         **meta.stamp(fetched, LATE_S, slot), "error": err, "v3_error": v3_error})
            continue
        try:
            oi = float(d["openInterest"])
        except (KeyError, TypeError, ValueError):
            oi = None
        row = {**base, "ok": oi is not None, "endpoint": endpoint, "open_interest": oi,
               "oi_raw": d.get("openInterest"), "exch_ts": d.get("time"),
               "exch_utc": ms_to_iso(d.get("time")), **meta.stamp(d["_fetched"], LATE_S, slot),
               "error": None if oi is not None else {"msg": f"unparseable openInterest: {d!r}"[:300]},
               "v3_error": v3_error}
        rows.append(row)
    return rows


def last_recorded_slot(symbols: list[str], now: datetime) -> datetime | None:
    """今天/昨天檔案裡已記錄的最晚預定時刻；新 run 從它之後開始，避免與前一個 run 重複取樣。"""
    latest = None
    for sym in symbols:
        for d in (now, now - timedelta(days=1)):
            for r in read_jsonl(DATA / "oi" / sym / f"{d:%Y-%m-%d}.jsonl"):
                t = r.get("sched_slot_utc")
                if t and not r.get("simulated"):
                    ts = datetime.fromisoformat(t.replace("Z", "+00:00"))
                    latest = ts if latest is None or ts > latest else latest
    return latest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration-min", type=float, default=120, help="本次 run 取樣多久（預設 2 小時）")
    ap.add_argument("--interval-s", type=int, default=PERIOD_S)
    a = ap.parse_args()

    meta = RunMeta("oi_snapshot", None)  # 長跑式：預定時刻逐樣本給，不用 run 層級推定
    symbols = WATCHLIST["oi"]
    client = Client()
    start = utcnow()
    step = a.interval_s
    # 預定時刻對齊整 5 分鐘。2026-12-09 修正（VM 實測）：舊版「首個 = start 之後的下一個邊界、end = start + duration」
    # → 偶數整點開火的 120 分長跑會取到下一輪的整點 slot、在下一輪開火時仍持鎖 → 下一輪被 skip，實際每 4 小時才跑一次。
    # 新版：首個 = start 所在（含）的邊界；end = 首個 + duration（不含）→ 120 分 = 該兩小時內 24 個 slot，
    # 於最後一個 slot（xx:55）後即結束，下一輪整點開火時鎖已釋放，從整點 slot 接續，無重疊、無缺口。
    first = datetime.fromtimestamp(int(start.timestamp()) // step * step, tz=timezone.utc)
    end = first + timedelta(minutes=a.duration_min)
    slot = first
    prev = last_recorded_slot(symbols, start)
    if prev is not None and slot <= prev:
        slot = prev + timedelta(seconds=step)
    log("info", f"長跑式 OI 取樣：{iso(start)} → {iso(end)}，每 {step}s，首個預定 {iso(slot)}"
                f"（前次最後 {iso(prev)}）")

    n_samples = n_fail = n_skipped = 0
    while slot < end:
        wait = (slot - utcnow()).total_seconds()
        if wait > 0:
            time.sleep(wait)
        elif wait < -step:  # 落後超過一個週期：該 slot 已無意義，顯式記錄後跳過
            for sym in symbols:
                append_jsonl(DATA / "oi" / sym / f"{slot:%Y-%m-%d}.jsonl",
                             [{"v": 1, "kind": "slot_skipped", "symbol": sym, "ok": False,
                               "sched_slot_utc": iso(slot), "checked_utc": iso(utcnow()),
                               "run_id": meta.run_id, "simulated": meta.stamp(utcnow())["simulated"],
                               "error": {"msg": "behind schedule"}}])
            n_skipped += 1
            slot += timedelta(seconds=step)
            continue
        rows = collect(client, symbols, meta, slot)
        for r in rows:
            day = (r["fetched_utc"] or "")[:10]
            append_jsonl(DATA / "oi" / r["symbol"] / f"{day}.jsonl", [r])
        failed = [r for r in rows if not r["ok"]]
        record_errors("oi_snapshot", [{"kind": "fetch", "symbol": r["symbol"], "sched_slot_utc": r["sched_slot_utc"],
                                       "fetched_utc": r["fetched_utc"], "error": r["error"]} for r in failed])
        n_samples += 1
        n_fail += len(failed)
        lags = [r["lag_s"] for r in rows if r.get("lag_s") is not None]
        log("info" if not failed else "warning",
            f"slot {iso(slot)} ok={len(rows) - len(failed)}/{len(rows)} lag_s≈{max(lags) if lags else None}"
            + (f" FAIL {[r['symbol'] for r in failed]}: {failed[0]['error']}" if failed else ""))
        slot += timedelta(seconds=step)

    meta.write_run_log({"mode": "long_running", "symbols": symbols, "duration_min": a.duration_min,
                        "interval_s": step, "n_samples": n_samples, "n_slots_skipped": n_skipped,
                        "n_fail_rows": n_fail})
    log("info", f"結束：{n_samples} 次取樣，跳過 {n_skipped} 個 slot，失敗列 {n_fail}")


if __name__ == "__main__":
    sys.exit(run_guarded("oi_snapshot", main))
