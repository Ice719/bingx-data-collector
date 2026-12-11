"""零費月手動方案：多日彙總正式 go/no-go（三個有效 session 集滿後出）。

  python scripts/book_gonogo.py 2026-12-08 2026-12-09 2026-12-10 --md reports/gonogo_2026-12-08_10.md

有效日 = data/book_depth/_sessions.jsonl 中 mode=scheduled_window、status=completed、degraded=false、ticks_skipped=0 的 session。
任一日期不是有效日 → 拒絕產出（exit 2）。只用該 session 的 run_id、排程視窗內、ok=true 的列（與 book_summary 相同口徑）。

判讀（沿用 book_summary 的使用者裁決 2026-12-04 門檻；主判據 = 開盤 0–15 分）：
- 每標的 × 名目層：三日合併的 p50 有效價差 → verdict()；另列逐日 verdict。
- **穩定性規則（本腳本補上、出數前寫定）**：逐日 verdict 不一致 → 取三日中最差者為該層判決（保守），並標 ⚠ 不穩定。
- 標的總判決 = 判決為 GO(taker both legs OK) 的最大名目層；沒有任何層 GO → 列出最佳層的判決。
- 建議名目上限 = min(GO 最大名目層, 最差單日前 3 檔 p10)；非 GO 標的 → 無（taker 不可）。
- 深度上限：三日合併 0–15m 的「前 3 檔不吃穿」名目 p10（與 book_summary 同定義），並列逐日 p10 取最小值。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from book_summary import N, REFUND_RT_BPS, ROOT, TOP_LEVELS, in_window, q, seg, verdict  # noqa: E402

RANK = {"GO(taker both legs OK)": 0, "AT_LEAST_ONE_MAKER_LEG": 1, "MAKER_ONLY(fill-rate risk)": 2, "NO-GO": 3, "NO_DATA": 4}


def sessions(dates):
    out = {}
    for line in (ROOT / "data" / "book_depth" / "_sessions.jsonl").read_text().splitlines():
        r = json.loads(line)
        if r.get("mode") == "scheduled_window" and r.get("session_et_date") in dates and r.get("status") == "completed" \
                and not r.get("degraded") and r.get("ticks_skipped") == 0:
            out[r["session_et_date"]] = r
    return out


def cap(rows):
    return sorted(min(sum(px * qq for px, qq in r["asks"][:TOP_LEVELS]), sum(px * qq for px, qq in r["bids"][:TOP_LEVELS]))
                  for r in rows if r.get("bids") and r.get("asks"))


def tier_stats(ok, n):
    k = f"eff_spread_bps_{n}"
    v = sorted(r[k] for r in ok if r.get(k) is not None)
    ins = round(100 * (1 - len(v) / len(ok)), 1) if ok else None
    p50, p90 = q(v, .5), q(v, .9)
    return {"n": len(ok), "p50": p50, "p90": p90, "insufficient_depth_pct": ins, "verdict": verdict(p50, ins),
            "net_bps_p50": round(REFUND_RT_BPS - p50, 3) if p50 is not None else None,
            "net_bps_at_p90": round(REFUND_RT_BPS - p90, 3) if p90 is not None else None,
            "net_positive_share": round(sum(REFUND_RT_BPS - x > 0 for x in v) / len(v), 3) if v else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dates", nargs="+")
    ap.add_argument("--md")
    a = ap.parse_args()
    ss = sessions(set(a.dates))
    missing = [d for d in a.dates if d not in ss]
    if missing:
        print(f"拒絕：非有效日 {missing}", file=sys.stderr)
        return 2
    out = {"dates": a.dates, "sessions": {d: {"run_id": ss[d]["run_id"], "ticks_planned": ss[d]["ticks_planned"],
                                              "ticks_skipped": ss[d]["ticks_skipped"], "degraded": ss[d]["degraded"]}
                                          for d in a.dates}, "symbols": {}}
    for d in sorted((ROOT / "data" / "book_depth").iterdir()):
        if not d.is_dir():
            continue
        per_day = {}
        for et in a.dates:
            f = d / f"{et}.jsonl"
            rows = [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []
            rows = [r for r in rows if r.get("kind") == "depth" and r.get("run_id") == ss[et]["run_id"]
                    and in_window(r["sched_tick_utc"]) and r["ok"] and seg(r["sched_tick_utc"]) == "0-15m"]
            per_day[et] = rows
        pooled = [r for et in a.dates for r in per_day[et]]
        s = {"tiers": {}, "depth_cap_0_15m_p10": {"pooled": q(cap(pooled), .1),
                                                   "per_day": {et: q(cap(per_day[et]), .1) for et in a.dates}}}
        for n in N:
            t = tier_stats(pooled, n)
            t["per_day"] = {et: tier_stats(per_day[et], n) for et in a.dates}
            days = [t["per_day"][et]["verdict"] for et in a.dates]
            t["stable"] = len(set(days)) == 1
            t["final"] = max(days + [t["verdict"]], key=RANK.get)
            s["tiers"][f"${n}"] = t
        go = [n for n in N if s["tiers"][f"${n}"]["final"] == "GO(taker both legs OK)"]
        best = min((s["tiers"][f"${n}"]["final"] for n in N), key=RANK.get)
        s["symbol_verdict"] = f"GO up to ${max(go)}" if go else best
        caps = [c for c in s["depth_cap_0_15m_p10"]["per_day"].values() if c is not None]
        s["depth_cap_0_15m_p10"]["min_day"] = min(caps) if caps else None
        # 建議名目上限 = min(GO 的最大名目層, 最差單日前 3 檔 p10)：價差判決走前 10 檔，深度上限只看前 3 檔，兩者取嚴
        s["recommended_notional_usdt"] = min(max(go), s["depth_cap_0_15m_p10"]["min_day"] or 0) if go else None
        out["symbols"][d.name] = s
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if a.md:
        Path(a.md).write_text(render(out))
    return 0


def render(o):
    mk = lambda x: "—" if x is None else (f"🟢 +{x:.3f}" if x > 0 else f"🔴 {x:.3f}")
    fm = lambda x: "—" if x is None else f"{x:,.0f}"
    L = [f"# 零費月 盤口 正式 go/no-go — {o['dates'][0]} … {o['dates'][-1]}（{len(o['dates'])} 個有效日）", "",
         "有效日檢查：" + "；".join(f"{d} {v['run_id']} ticks {v['ticks_planned'] - v['ticks_skipped']}/{v['ticks_planned']}"
                                 f"{' degraded' if v['degraded'] else ''}" for d, v in o["sessions"].items()), "",
         f"淨期望（每來回）= refund {REFUND_RT_BPS / 2} bps × 2 − 有效價差。主判據 = 開盤 0–15 分、三日合併 p50；"
         "逐日判決不一致 → 取最差（⚠）。門檻：≤0.9 GO／≤1.8 至少一腿 maker／>1.8 僅 maker／>4 或深度不足>5% NO-GO。", "",
         "## 標的判決", "", "| 標的 | **判決** | **建議名目上限（USDT）** | 深度上限 p10（三日合併） | 深度上限 p10（最差單日） |", "|---|---|---|---|---|"]
    for sym, s in o["symbols"].items():
        c = s["depth_cap_0_15m_p10"]
        L.append(f"| {sym} | **{s['symbol_verdict']}** | **{fm(s['recommended_notional_usdt'])}** | {fm(c['pooled'])} | {fm(c['min_day'])} |")
    L += ["", "建議名目上限 = min(判決為 GO 的最大名目層, 最差單日 0–15m 前 3 檔深度 p10)；非 GO 標的不給 taker 名目（需 maker 腿，執行器尚無 LIMIT 路徑）。"]
    L += ["", "## 淨期望表（0–15 分，三日合併）", "",
          "| 標的 | 層 | n | 價差 p50 | p90 | 淨 bps p50 | 淨 bps @p90 | 淨正比例 | 逐日判決 | 最終 |", "|---|---|---|---|---|---|---|---|---|---|"]
    short = {"GO(taker both legs OK)": "GO", "AT_LEAST_ONE_MAKER_LEG": "1-maker", "MAKER_ONLY(fill-rate risk)": "maker-only",
             "NO-GO": "NO-GO", "NO_DATA": "—"}
    for sym, s in o["symbols"].items():
        for n in N:
            t = s["tiers"][f"${n}"]
            days = "/".join(short[t["per_day"][d]["verdict"]] for d in o["dates"])
            L.append(f"| {sym} | ${n} | {t['n']} | {t['p50']} | {t['p90']} | {mk(t['net_bps_p50'])} | {mk(t['net_bps_at_p90'])} | "
                     f"{t['net_positive_share']} | {days} | {short[t['final']]}{'' if t['stable'] else ' ⚠'} |")
    L += ["", "## 逐日 0–15m p50 有效價差（bps）", "", "| 標的 | 層 | " + " | ".join(o["dates"]) + " |", "|---|---|" + "---|" * len(o["dates"])]
    for sym, s in o["symbols"].items():
        for n in N:
            t = s["tiers"][f"${n}"]
            L.append(f"| {sym} | ${n} | " + " | ".join(str(t["per_day"][d]["p50"]) for d in o["dates"]) + " |")
    L += ["", "## 逐日深度上限 p10（0–15m，USDT）", "", "| 標的 | " + " | ".join(o["dates"]) + " |", "|---|" + "---|" * len(o["dates"])]
    for sym, s in o["symbols"].items():
        L.append(f"| {sym} | " + " | ".join(fm(s["depth_cap_0_15m_p10"]["per_day"][d]) for d in o["dates"]) + " |")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
