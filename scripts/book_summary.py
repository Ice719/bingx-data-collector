"""盤口錄製摘要（零費月手動方案 go/no-go）：各標的三層名目（$100/$500/$1000）有效價差分布。

  python scripts/book_summary.py <ET日期> [--run-id-prefix launchd-]

有效價差 = 吃穿 $N 的買進均價 − 賣出均價，除以 mid（bps）= 一次來回的盤口成本（不含手續費）。
go/no-go 判讀（使用者裁決 2026-12-04，以 p50 判；p90 照列並套同規則）：
  深度不足快照 > 5% 或 p50 > 4 bps   → NO-GO
  p50 ≤ 0.9 bps（0.009%）           → GO（taker 來回皆可）
  0.9 < p50 ≤ 1.8 bps（0.018%）     → 至少一腿 maker
  p50 > 1.8 bps                      → 僅限 maker（非 NO-GO；註記成交率風險）
單位抽查：每標的附一行原始例證（中位附近的快照），含 bid/ask/mid 與「依存檔前 10 檔獨立重算」的 $100 有效價差，
  單位 bps = (買進均價 − 賣出均價) / mid × 10^4；盤口數量為標的單位（非張數），名目 = 價 × 量（USDT）。
分段：開盤前（09:25–09:30 ET）、開盤 0–15 分、15–60 分、60 分以後。只用 ok=true 的列；深度不足的列另計比例。
"""
import argparse
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
N = (100, 500, 1000)
GO_BPS, ONE_MAKER_BPS, NOGO_BPS, NOGO_DEPTH_PCT = 0.9, 1.8, 4.0, 5.0


def verdict(x, insuff=None):
    if x is None:
        return "NO_DATA"
    if (insuff is not None and insuff > NOGO_DEPTH_PCT) or x > NOGO_BPS:
        return "NO-GO"
    if x <= GO_BPS:
        return "GO(taker both legs OK)"
    if x <= ONE_MAKER_BPS:
        return "AT_LEAST_ONE_MAKER_LEG"
    return "MAKER_ONLY(fill-rate risk)"


def walk(levels, notional):
    """獨立重算（不呼叫收集器）：逐檔吃到 notional USDT，回 (均價, 用到的檔數)。"""
    cost, qty = 0.0, 0.0
    for i, (px, q) in enumerate(levels, 1):
        take = min(notional - cost, px * q)
        cost += take
        qty += take / px
        if notional - cost <= 1e-9:
            return cost / qty, i
    return None, len(levels)


def example(ok):
    xs = sorted((r for r in ok if r.get("eff_spread_bps_100") is not None), key=lambda r: r["eff_spread_bps_100"])
    if not xs:
        return None
    r = xs[len(xs) // 2]
    bid, ask = r["bids"][0][0], r["asks"][0][0]
    mid = (bid + ask) / 2
    buy, nb = walk(r["asks"], 100)
    sell, ns = walk(r["bids"], 100)
    re = (buy - sell) / mid * 1e4 if buy and sell else None
    return {"sched_tick_utc": r["sched_tick_utc"], "bid": bid, "ask": ask, "mid": round(mid, 6),
            "top_bid_qty": r["bids"][0][1], "top_ask_qty": r["asks"][0][1],
            "top_spread_px": round(ask - bid, 6), "top_spread_bps": round((ask - bid) / mid * 1e4, 4),
            "$100_buy_avg": buy, "$100_sell_avg": sell, "levels_used_buy/sell": [nb, ns],
            "$100_eff_spread_bps_recomputed": round(re, 4) if re is not None else None,
            "$100_eff_spread_bps_stored": r["eff_spread_bps_100"],
            "formula": "(buy_avg - sell_avg) / mid * 1e4  [bps; 1 bps = 0.01%]"}


def seg(ts: str) -> str:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET)
    m = (t.hour * 60 + t.minute) - (9 * 60 + 30)
    return "pre_open" if m < 0 else "0-15m" if m < 15 else "15-60m" if m < 60 else "60m+"


def q(xs, p):
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("et_date")
    ap.add_argument("--run-id-prefix", default="")
    a = ap.parse_args()
    out = {}
    for d in sorted((ROOT / "data" / "book_depth").iterdir()):
        f = d / f"{a.et_date}.jsonl"
        if not d.is_dir() or not f.exists():
            continue
        rows = [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
        rows = [r for r in rows if r.get("kind") == "depth" and str(r.get("run_id") or "").startswith(a.run_id_prefix)]
        ok = [r for r in rows if r["ok"]]
        sym = {"n_rows": len(rows), "n_ok": len(ok), "fail_rate": round(1 - len(ok) / len(rows), 4) if rows else None,
               "mid_median": q(sorted(r["mid"] for r in ok), 0.5)}
        for n in N:
            k = f"eff_spread_bps_{n}"
            xs = sorted(r[k] for r in ok if r.get(k) is not None)
            sym[f"${n}"] = {"p10": q(xs, .1), "p50": q(xs, .5), "p90": q(xs, .9), "p99": q(xs, .99),
                            "mean": round(statistics.fmean(xs), 2) if xs else None,
                            "insufficient_depth_pct": round(100 * (1 - len(xs) / len(ok)), 1) if ok else None,
                            "by_segment_p50": {s: q(sorted(r[k] for r in ok if r.get(k) is not None and seg(r["sched_tick_utc"]) == s), .5)
                                               for s in ("pre_open", "0-15m", "15-60m", "60m+")}}
            b = sym[f"${n}"]
            b["verdict_p50"] = verdict(b["p50"], b["insufficient_depth_pct"])
            b["verdict_p90"] = verdict(b["p90"], b["insufficient_depth_pct"])
            b["verdict_by_segment_p50"] = {s: verdict(v) for s, v in b["by_segment_p50"].items()}
        sym["unit_check_example"] = example(ok)
        out[d.name] = sym
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    sys.exit(main())
