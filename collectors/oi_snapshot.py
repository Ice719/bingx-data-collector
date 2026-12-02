"""OI 快照（每 5 分鐘）→ data/oi/{symbol}/{YYYY-MM-DD}.jsonl

V8 實測（2026-12-02）：BingX 只提供 OI「當下快照」，沒有歷史端點，所以錯過的時點永遠補不回來。
主路徑：v3 全市場快照一次取回再過濾（1 個請求）。v3 失敗時改逐檔打 v2。
每個 symbol 每次執行一定寫一行：成功 ok=true；失敗 ok=false 並附 error（禁止靜默跳過）。
失敗同時寫進 data/_errors/oi_snapshot/；一律 exit 0。紅燈由每日 collector-health 判定。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import DATA, RunMeta, append_jsonl, log, ms_to_iso, record_errors, run_guarded, utcnow  # noqa: E402

PERIOD_S = 300
LATE_S = 300  # 晚於推定排程槽 5 分鐘以上 → degraded


def collect(client: Client, symbols: list[str], meta: RunMeta) -> list[dict]:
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
                         **meta.stamp(fetched, LATE_S), "error": err, "v3_error": v3_error})
            continue
        try:
            oi = float(d["openInterest"])
        except (KeyError, TypeError, ValueError):
            oi = None
        row = {**base, "ok": oi is not None, "endpoint": endpoint, "open_interest": oi,
               "oi_raw": d.get("openInterest"), "exch_ts": d.get("time"),
               "exch_utc": ms_to_iso(d.get("time")), **meta.stamp(d["_fetched"], LATE_S),
               "error": None if oi is not None else {"msg": f"unparseable openInterest: {d!r}"[:300]},
               "v3_error": v3_error}
        rows.append(row)
    return rows


def main() -> int:
    meta = RunMeta("oi_snapshot", PERIOD_S)
    symbols = WATCHLIST["oi"]
    rows = collect(Client(), symbols, meta)
    for r in rows:
        day = (r["fetched_utc"] or "")[:10]
        append_jsonl(DATA / "oi" / r["symbol"] / f"{day}.jsonl", [r])
        if r["ok"]:
            log("info", f"OK {r['symbol']} oi={r['open_interest']} lag_s={r['lag_s']}")
        else:
            log("warning", f"FAIL {r['symbol']}: {r['error']}")
    failed = [r for r in rows if not r["ok"]]
    record_errors("oi_snapshot", [{"kind": "fetch", "symbol": r["symbol"], "fetched_utc": r["fetched_utc"],
                                   "error": r["error"]} for r in failed])
    meta.write_run_log({"symbols": symbols, "n_ok": len(rows) - len(failed), "n_fail": len(failed),
                        "failed": [r["symbol"] for r in failed]})


if __name__ == "__main__":
    sys.exit(run_guarded("oi_snapshot", main))
