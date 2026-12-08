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
REFUND_RT_BPS = 0.45 * 2   # 零費月 refund 0.45 bps／腿 × 2 腿
TOP_LEVELS = 3
SEGS = ("pre_open", "0-15m", "15-60m", "60m+")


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


def in_window(ts: str) -> bool:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET)
    m = (t.hour * 60 + t.minute) - (9 * 60 + 30)
    return -5 <= m < 85


def q(xs, p):
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("et_date")
    ap.add_argument("--run-id-prefix", default="")
    ap.add_argument("--md", help="另寫一份 markdown 報告（淨期望標色、深度上限、單位抽查）")
    a = ap.parse_args()
    out = {}
    for d in sorted((ROOT / "data" / "book_depth").iterdir()):
        f = d / f"{a.et_date}.jsonl"
        if not d.is_dir() or not f.exists():
            continue
        rows = [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
        rows = [r for r in rows if r.get("kind") == "depth" and str(r.get("run_id") or "").startswith(a.run_id_prefix)]
        # 只算排程視窗 09:25–10:55 ET 內的列（排除手動/測試觸發的視窗外列，例如 VM 驗收時的 --now 測試）
        rows = [r for r in rows if in_window(r["sched_tick_utc"])]
        ok = [r for r in rows if r["ok"]]
        sym = {"n_rows": len(rows), "n_ok": len(ok), "fail_rate": round(1 - len(ok) / len(rows), 4) if rows else None,
               "mid_median": q(sorted(r["mid"] for r in ok), 0.5)}
        for n in N:
            k = f"eff_spread_bps_{n}"
            xs = sorted(r[k] for r in ok if r.get(k) is not None)
            sym[f"${n}"] = {"p10": q(xs, .1), "p50": q(xs, .5), "p90": q(xs, .9), "p99": q(xs, .99),
                            "mean": round(statistics.fmean(xs), 2) if xs else None,
                            "insufficient_depth_pct": round(100 * (1 - len(xs) / len(ok)), 1) if ok else None,
                            "by_segment": {}}
            b = sym[f"${n}"]
            b["verdict_p50"] = verdict(b["p50"], b["insufficient_depth_pct"])
            b["verdict_p90"] = verdict(b["p90"], b["insufficient_depth_pct"])
            b["net_bps_p50"] = round(REFUND_RT_BPS - b["p50"], 3) if b["p50"] is not None else None
            for sg in SEGS:
                seg_ok = [r for r in ok if seg(r["sched_tick_utc"]) == sg]
                v = sorted(r[k] for r in seg_ok if r.get(k) is not None)
                ins = round(100 * (1 - len(v) / len(seg_ok)), 1) if seg_ok else None
                p50, p90 = q(v, .5), q(v, .9)
                b["by_segment"][sg] = {
                    "n": len(seg_ok), "p50": p50, "p90": p90, "insufficient_depth_pct": ins,
                    "verdict_p50": verdict(p50, ins),
                    # 淨期望（每來回）= refund 0.45 bps × 2 − 有效價差；p50 對應中位，p90 對應差的尾端
                    "net_bps_p50": round(REFUND_RT_BPS - p50, 3) if p50 is not None else None,
                    "net_bps_at_p90_spread": round(REFUND_RT_BPS - p90, 3) if p90 is not None else None,
                    "net_positive_share": round(sum(REFUND_RT_BPS - x > 0 for x in v) / len(v), 3) if v else None}
        # 深度倉位上限：每快照「買賣兩側各自前 3 檔名目（價×量，USDT）」取較小者 = 來回都不吃穿第 3 檔的最大名目
        cap = lambda rows: sorted(min(sum(px * qq for px, qq in r["asks"][:TOP_LEVELS]),
                                      sum(px * qq for px, qq in r["bids"][:TOP_LEVELS])) for r in rows if r.get("bids") and r.get("asks"))
        sym["depth_cap_top3_usdt"] = {"recommended": "p10 (0-15m)","all": {"p10": q(cap(ok), .1), "p50": q(cap(ok), .5)},
                                      **{sg: {"p10": q(cap([r for r in ok if seg(r["sched_tick_utc"]) == sg]), .1),
                                              "p50": q(cap([r for r in ok if seg(r["sched_tick_utc"]) == sg]), .5)} for sg in SEGS}}
        sym["unit_check_example"] = example(ok)
        out[d.name] = sym
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if a.md:
        Path(a.md).write_text(render_md(out, a.et_date))


def render_md(out, et_date):
    mark = lambda x: "—" if x is None else (f"🟢 +{x:.3f}" if x > 0 else f"🔴 {x:.3f}")
    L = [f"# 盤口 go/no-go — ET {et_date}", "",
         f"淨期望 = refund {REFUND_RT_BPS / 2} bps × 2 − 有效價差（bps／每來回，未計滑點外的其他成本）。**主判據：開盤後 0–15 分。** 🟢 正、🔴 負。", "",
         "## 主判據：0–15 分（p50）", "",
         "| 標的 | 層 | n | 有效價差 p50 | p90 | 深度不足% | 判讀 | 淨 bps（p50） | 淨 bps（p90 價差） | 淨正比例 |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for sym, v in out.items():
        for n in N:
            g = v[f"${n}"]["by_segment"]["0-15m"]
            L.append(f"| {sym} | ${n} | {g['n']} | {g['p50']} | {g['p90']} | {g['insufficient_depth_pct']} | {g['verdict_p50']} | "
                     f"{mark(g['net_bps_p50'])} | {mark(g['net_bps_at_p90_spread'])} | {g['net_positive_share']} |")
    L += ["", "## 全時段 × 名目：淨 bps（p50）", "", "| 標的 | 層 | " + " | ".join(SEGS) + " | 全段 |", "|---|---|" + "---|" * (len(SEGS) + 1)]
    for sym, v in out.items():
        for n in N:
            b = v[f"${n}"]
            L.append(f"| {sym} | ${n} | " + " | ".join(mark(b["by_segment"][sg]["net_bps_p50"]) for sg in SEGS) + f" | {mark(b['net_bps_p50'])} |")
    L += ["", "## 深度倉位上限（前 3 檔不吃穿的最大來回名目，USDT）", "",
          "**建議值一律採 p10**（深度為脈衝式，p50 會高估可用尺寸）；p50 僅列參考。", "",
          "| 標的 | **建議上限（0–15m p10）** | 全段 p10 | 參考：0–15m p50 | 參考：全段 p50 |", "|---|---|---|---|---|"]
    for sym, v in out.items():
        c = v["depth_cap_top3_usdt"]
        f = lambda x: "—" if x is None else f"{x:,.0f}"
        L.append(f"| {sym} | **{f(c['0-15m']['p10'])}** | {f(c['all']['p10'])} | {f(c['0-15m']['p50'])} | {f(c['all']['p50'])} |")
    L += ["", "## 單位抽查（每標的一行原始快照，獨立重算）", ""]
    for sym, v in out.items():
        e = v["unit_check_example"]
        if e:
            L.append(f"- {sym} @ {e['sched_tick_utc']}: bid {e['bid']} / ask {e['ask']} / mid {e['mid']} → 頂檔價差 {e['top_spread_px']} = "
                     f"{e['top_spread_bps']} bps；$100 有效價差 重算 {e['$100_eff_spread_bps_recomputed']} bps（存檔 {e['$100_eff_spread_bps_stored']}）")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
