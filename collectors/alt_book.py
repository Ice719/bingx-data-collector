"""S-XS1 宇宙山寨盤口採樣 → data/alt_book/{symbol}/{YYYY-MM}.jsonl（2026-12-20 擁有者指示）。

目的：G2/G6 前以實測取代 S-XS1 G1 的 20 bps 滑價壓力假設（以新協定版本採用，不回溯 G1）。
標的：watchlist.json 的 alt_book（S-XS1 point-in-time 宇宙的 BingX 對映合約；宇宙每月換，需手動更新 watchlist）。
時點：每日 4 個 UTC 時點各記一次前 10 檔深度（sched.py）：
  asia 02:30（台北 10:30）、europe 09:30（倫敦冬令 09:30）、us 15:00（紐約冬令 10:00）、late 21:30（美股收盤後、台北 05:30，全日最薄段）。
  均避開 00/08/16 UTC 資金費結算。
每檔每次一列；失敗 5 秒後重試一次，仍失敗寫 ok=false（顯式失敗，不靜默）。
欄位沿用 us_open_book v2：bid/ask/mid、spread_bps、吃穿 $100/$500/$1000 的有效價差 eff_spread_bps_N（來回、bps、不含手續費）、
前 10 檔 bids/asks 原始值。每次採樣另寫一行 data/alt_book/_sessions.jsonl（每檔 ok 與有效價差摘要），供 health 與彙總。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import DATA, RunMeta, append_jsonl, iso, log, record_errors, run_guarded, simulated, utcnow  # noqa: E402
from collectors.us_open_book import DEPTH_LEVELS, NOTIONALS, effective_spreads  # noqa: E402

OUT = "alt_book"
SLOTS = {"asia": (2, 30), "europe": (9, 30), "us": (15, 0), "late": (21, 30)}


def fetch(client: Client, sym: str, base: dict, retry_s: float) -> dict:
    err = None
    for attempt in range(2):
        try:
            d = client.depth(sym, DEPTH_LEVELS)
            fetched = utcnow()
            bids, asks = d["bids"], d["asks"]
            mid = (bids[0][0] + asks[0][0]) / 2
            eff = effective_spreads(bids, asks)
            return {**base, "ok": True, "attempt": attempt + 1, "fetched_utc": iso(fetched), "exch_ts": d.get("T"),
                    "bid": bids[0][0], "ask": asks[0][0], "mid": mid,
                    "spread_bps": round((asks[0][0] - bids[0][0]) / mid * 1e4, 4), **eff,
                    "depth_usd_bid": round(sum(p * q for p, q in bids), 2),
                    "depth_usd_ask": round(sum(p * q for p, q in asks), 2),
                    "insufficient_depth": [n for n in NOTIONALS if eff[f"eff_spread_bps_{n}"] is None],
                    "bids": bids, "asks": asks, "error": None}
        except (BingXAPIError, KeyError, TypeError, ValueError, IndexError, ZeroDivisionError) as exc:
            err = exc.as_dict() if isinstance(exc, BingXAPIError) else {"msg": repr(exc)[:300]}
            if attempt == 0:
                time.sleep(retry_s)
    return {**base, "ok": False, "attempt": 2, "fetched_utc": iso(utcnow()), "error": err}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", required=True, choices=[*SLOTS, "manual"])
    ap.add_argument("--pace-s", type=float, default=1.0)
    ap.add_argument("--retry-s", type=float, default=5.0)
    a = ap.parse_args()
    meta = RunMeta(OUT, None)
    symbols = WATCHLIST["alt_book"]
    start = utcnow()
    base_common = {"v": 1, "kind": "depth", "slot": a.slot, "run_id": meta.run_id, "trigger": meta.trigger,
                   "simulated": simulated(), "sched_date_utc": start.date().isoformat()}
    client = Client(min_interval_s=a.pace_s, timeout=8, retries=0)
    rows = []
    for s in symbols:
        r = fetch(client, s, {**base_common, "symbol": s}, a.retry_s)
        rows.append(r)
        append_jsonl(DATA / OUT / s / f"{start:%Y-%m}.jsonl", [r])
    fails = [r for r in rows if not r["ok"]]
    record_errors(OUT, [{"kind": "fetch", "symbol": r["symbol"], "slot": a.slot, "error": r["error"]} for r in fails])
    per = {r["symbol"]: ({"ok": True, "spread_bps": r["spread_bps"],
                          **{f"eff_{n}": r[f"eff_spread_bps_{n}"] for n in NOTIONALS}} if r["ok"]
                         else {"ok": False, "error": (r["error"] or {}).get("msg", "")[:120]}) for r in rows}
    sess = {"v": 1, "status": "completed", "slot": a.slot, "run_id": meta.run_id, "trigger": meta.trigger,
            "simulated": simulated(), "start_utc": iso(start), "finished_utc": iso(utcnow()),
            "n_symbols": len(rows), "n_fail": len(fails), "per_symbol": per}
    append_jsonl(DATA / OUT / "_sessions.jsonl", [sess])
    meta.write_run_log({k: v for k, v in sess.items() if k not in ("v", "per_symbol")})
    log("info" if not fails else "warning", f"alt_book {a.slot}: {len(rows) - len(fails)}/{len(rows)} ok")
    return 0


if __name__ == "__main__":
    sys.exit(run_guarded(OUT, main))
