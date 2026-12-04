"""盤口錄製摘要（零費月手動方案 go/no-go）：各標的三層名目（$100/$500/$1000）有效價差分布。

  python scripts/book_summary.py <ET日期> [--run-id-prefix launchd-]

有效價差 = 吃穿 $N 的買進均價 − 賣出均價，除以 mid（bps）= 一次來回的盤口成本（不含手續費）。
go/no-go 門檻（零費月手動方案，使用者裁決 2026-12-04）：0.009% = 0.9 bps、0.018% = 1.8 bps。
  判讀（假設，待確認）：p50 ≤ 0.9 → GO；0.9 < p50 ≤ 1.8 → MARGINAL；p50 > 1.8 或深度不足 > 5% → NO-GO。
  同時列 p90 對門檻的判讀，看尾端。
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
GO_BPS, NOGO_BPS = 0.9, 1.8


def verdict(x, insuff=0.0):
    if x is None:
        return "NO_DATA"
    if insuff and insuff > 5:
        return "NO-GO(depth)"
    return "GO" if x <= GO_BPS else "MARGINAL" if x <= NOGO_BPS else "NO-GO"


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
        out[d.name] = sym
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    sys.exit(main())
