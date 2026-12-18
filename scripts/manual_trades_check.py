"""零費月手動日誌檢查（見 manual/README.md）。  python3 scripts/manual_trades_check.py [path]"""
import json
import sys
from datetime import datetime
from pathlib import Path

REFUND_PER_LEG = 0.000045            # 0.0045%/腿（MEMBER_BOT_PLAN v0.8 零費月返現）
REQ = ["trade_id", "symbol", "side", "qty", "entry_ts_utc", "exit_ts_utc", "entry_px", "exit_px", "entry_order", "exit_order",
       "entry_bid", "entry_ask", "exit_bid", "exit_ask", "fee_paid_usdt"]


def main(path):
    rows = [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]
    void = {r["void"] for r in rows if "void" in r}
    out, bad = [], 0
    for r in rows:
        if "void" in r or r.get("trade_id") in void:
            continue
        miss = [k for k in REQ if r.get(k) in (None, "")]
        if miss or r["side"] not in ("LONG", "SHORT"):
            print(f"✗ {r.get('trade_id')}: 缺欄位 {miss} 或 side 錯"); bad += 1; continue
        for k in ("entry_ts_utc", "exit_ts_utc"):
            datetime.fromisoformat(r[k].replace("Z", "+00:00"))
        s = 1 if r["side"] == "LONG" else -1
        m_in, m_out = (r["entry_bid"] + r["entry_ask"]) / 2, (r["exit_bid"] + r["exit_ask"]) / 2
        n_in, n_out = r["qty"] * r["entry_px"], r["qty"] * r["exit_px"]
        slip_in = s * (r["entry_px"] - m_in) / m_in * 1e4          # 不利為正
        slip_out = -s * (r["exit_px"] - m_out) / m_out * 1e4
        refund = REFUND_PER_LEG * (n_in + n_out)
        fee_bps = r["fee_paid_usdt"] / ((n_in + n_out) / 2) * 1e4
        pnl = s * (r["exit_px"] - r["entry_px"]) * r["qty"]
        out.append({"trade_id": r["trade_id"], "symbol": r["symbol"], "notional_in": round(n_in, 2),
                    "spread_in_bps": round((r["entry_ask"] - r["entry_bid"]) / m_in * 1e4, 3),
                    "spread_out_bps": round((r["exit_ask"] - r["exit_bid"]) / m_out * 1e4, 3),
                    "slip_bps": round(slip_in + slip_out, 3), "refund_est_usdt": round(refund, 4),
                    "net_cost_side_bps": round(0.9 - slip_in - slip_out - fee_bps, 3), "price_pnl_usdt": round(pnl, 4)})
    for o in out:
        print(o)
    if out:
        print(f"n={len(out)}  平均淨成本面 bps={sum(o['net_cost_side_bps'] for o in out) / len(out):.3f}  "
              f"refund 估計合計 {sum(o['refund_est_usdt'] for o in out):.4f} USDT  方向損益合計 {sum(o['price_pnl_usdt'] for o in out):.4f} USDT")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "manual/manual_trades.jsonl"))
