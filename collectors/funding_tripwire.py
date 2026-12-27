"""CC1b 資金費絆線（2026-12-27 擁有者指示）：S-CC1 入墳後的復活條件監測。每日一次。

指標：主流幣（BTC ETH SOL BNB XRP DOGE ADA AVAX LINK SUI）各自「過去 30 日已結算費率（8h 基準化）的中位數」，
再取跨幣中位數 → median30_bps。條件：median30_bps ≥ 2.5 bp/8h **連續 7 個每日值** → 觸發「CC1b 復活條件達成」。
觸發後：送 TG（env TG_BOT_TOKEN、TG_CHAT_ID；fly secrets），只送一次（狀態檔記錄）；若 TG 未設定，
狀態記 alert_pending_no_tg，health 檢查會亮紅燈（經 healthchecks 告警），不靜默。
屆時以告警日之後的全新資料重開 CC1b（新 G0、n 繼承；見 AI_Trading_Crypto/docs/STRATEGY_CANDIDATES.md）。
輸出：data/funding_tripwire/daily.jsonl（每日一行）、data/funding_tripwire/state.json。
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import DATA, RunMeta, append_jsonl, iso, log, read_jsonl, run_guarded, utcnow  # noqa: E402

COINS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI"]
THRESH_BPS, DAYS_REQ, WIN_D = 2.5, 7, 30
OUT = DATA / "funding_tripwire"
H8 = 8 * 3_600_000


def coin_median(c: Client, coin: str, now_ms: int) -> float | None:
    d = c.get("/openApi/swap/v2/quote/fundingRate", {"symbol": f"{coin}-USDT", "limit": 1000})
    rows = sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in d)
    rows = [r for r in rows if r[0] <= now_ms]
    r8 = []
    for i, (t, r) in enumerate(rows):
        if t < now_ms - WIN_D * 86_400_000:
            continue
        iv = min(max(t - rows[i - 1][0], 3_600_000), H8) if i > 0 else H8
        r8.append(r * H8 / iv * 1e4)
    return statistics.median(r8) if len(r8) >= WIN_D * 2 else None      # 至少約 2/3 的結算點才算


def streak_days(rows: list[dict], today) -> int:
    """從 today 往回數：連續日曆日、每日 median30_bps ≥ 門檻的天數（缺一天即中斷）。"""
    by = {r["date"]: r.get("median30_bps") for r in rows}
    n = 0
    while True:
        v = by.get((today - timedelta(days=n)).isoformat())
        if v is None or v < THRESH_BPS:
            return n
        n += 1


def send_tg(text: str) -> bool:
    tok, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not tok or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=15) as r:
        return r.status == 200


def main() -> int:
    meta = RunMeta("funding_tripwire", None)
    now = utcnow()
    now_ms = int(now.timestamp() * 1000)
    c = Client(min_interval_s=0.5, timeout=15, retries=2)
    per, errs = {}, []
    for coin in COINS:
        try:
            per[coin] = coin_median(c, coin, now_ms)
        except (BingXAPIError, KeyError, ValueError) as e:
            per[coin] = None
            errs.append(f"{coin}: {str(e)[:120]}")
    vals = [v for v in per.values() if v is not None]
    med = statistics.median(vals) if len(vals) >= 7 else None
    day = now.date().isoformat()
    hist = [r for r in read_jsonl(OUT / "daily.jsonl") if r.get("date") != day]
    row = {"v": 1, "date": day, "checked_utc": iso(now), "run_id": meta.run_id, "median30_bps": med,
           "per_coin_median30_bps": per, "n_coins": len(vals), "errors": errs, "threshold_bps": THRESH_BPS}
    append_jsonl(OUT / "daily.jsonl", [row])
    streak = streak_days(hist + [row], now.date())
    sp = OUT / "state.json"
    state = json.loads(sp.read_text()) if sp.exists() else {"fired": False}
    state.update({"last_date": day, "streak_days": streak, "last_median30_bps": med})
    if streak >= DAYS_REQ and not state.get("fired"):
        msg = (f"⚠️ CC1b 復活條件達成：主流幣 30 日中位資金費 {med:.2f} bp/8h ≥ {THRESH_BPS}，已連續 {streak} 日"
               f"（{day}）。依 2026-12-27 裁決，以今日之後的全新資料重開 CC1b（新 G0、n 繼承）。")
        try:
            sent = send_tg(msg)
        except Exception as e:  # noqa: BLE001
            sent = False
            errs.append(f"tg: {e!r}"[:200])
        state.update({"fired": True, "fired_date": day, "status": "alert_sent" if sent else "alert_pending_no_tg", "message": msg})
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    meta.write_run_log({"status": "completed", "median30_bps": med, "streak_days": streak, "fired": state.get("fired"),
                        "n_errors": len(errs)})
    log("info", f"funding_tripwire {day}: median30={med} streak={streak} fired={state.get('fired')} errors={len(errs)}")
    return 0


if __name__ == "__main__":
    sys.exit(run_guarded("funding_tripwire", main))
