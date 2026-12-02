"""資金費率（每 8 小時，結算後 10 分鐘）。

兩路輸出：
1. 當下快照（premiumIndex：目前費率、下次結算時間、標記/指數價）
   → data/funding/{symbol}/snapshots/{YYYY-MM}.jsonl
2. 歷史結算紀錄（fundingRate 歷史端點）→ data/funding/{symbol}/history.jsonl
   以 fundingTime 去重後 append（append-only；檔內不保證排序，讀取端自行排序）。
   補洞：每次都從最新往回用 endTime 翻頁到端點回空（保留期上限）為止，不在碰到已知紀錄時提早停，
   所以任何一次漏抓（含中段）都會在之後的執行補上。每標的約 3–5 個請求，成本可忽略。

2026-12-02 實測：startTime 參數被忽略；endTime 有效（回傳 ≤ endTime 的最新 limit 筆）；
超出保留期回 code=0、data=null。實際可回補深度以 run log 的 earliest_utc 為準。
端點不穩定：相同請求連續兩次曾分別回 1000 筆與 903 筆，也曾對有資料的 endTime 回空。
因此空頁重試 3 次才認定到底；仍可能提早認定到底 → 下次執行會再翻一次全段補上，
殘留缺口記在 gaps.jsonl。

補完後檢查相鄰結算間隔：大於該標的結算週期 → 記為 gap（run log + 資料夾內 gaps 檔），不靜默。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bdc import WATCHLIST  # noqa: E402
from bdc.client import BingXAPIError, Client  # noqa: E402
from bdc.store import (DATA, RunMeta, append_jsonl, iso, log, ms_to_iso,  # noqa: E402
                       read_jsonl, record_errors, run_guarded, utcnow)

PERIOD_S = 8 * 3600
LATE_S = 3600
MAX_PAGES = 50


def snapshot(client: Client, sym: str, meta: RunMeta) -> dict:
    try:
        d = client.premium_index(sym)
        fetched = utcnow()
        interval_h = d.get("fundingIntervalHours")
        return {"v": 1, "symbol": sym, "ok": True, "last_funding_rate": float(d["lastFundingRate"]),
                "next_funding_utc": ms_to_iso(d.get("nextFundingTime")),
                "next_funding_ts": d.get("nextFundingTime"), "interval_h": interval_h,
                "mark_price": float(d["markPrice"]) if d.get("markPrice") else None,
                "index_price": float(d["indexPrice"]) if d.get("indexPrice") else None,
                "raw": d, **meta.stamp(fetched, LATE_S), "error": None}
    except (BingXAPIError, KeyError, TypeError, ValueError) as exc:
        err = exc.as_dict() if isinstance(exc, BingXAPIError) else {"msg": repr(exc)[:300]}
        return {"v": 1, "symbol": sym, "ok": False, **meta.stamp(utcnow(), LATE_S), "error": err}


def backfill_history(client: Client, sym: str, meta: RunMeta) -> dict:
    hist_path = DATA / "funding" / sym / "history.jsonl"
    known = {int(r["fundingTime"]) for r in read_jsonl(hist_path)}
    new: dict[int, dict] = {}
    end_ms: int | None = None
    pages, stop_reason = 0, "max_pages"
    try:
        while pages < MAX_PAGES:
            page = client.funding_history(sym, end_ms=end_ms, limit=1000)
            pages += 1
            empty_retries = 0
            # 實測端點不穩定：同一請求有時回空、有時筆數不同。空頁重試 3 次才認定「到底」。
            while not page and empty_retries < 3:
                time.sleep(2.0 * (empty_retries + 1))
                page = client.funding_history(sym, end_ms=end_ms, limit=1000)
                empty_retries += 1
                pages += 1
            if not page:
                stop_reason = f"endpoint_exhausted(confirmed_after_{empty_retries}_retries)"
                break
            times = [int(r["fundingTime"]) for r in page]
            fresh = [r for r in page if int(r["fundingTime"]) not in known and int(r["fundingTime"]) not in new]
            fetched = iso(utcnow())
            for r in fresh:
                t = int(r["fundingTime"])
                new[t] = {"v": 1, "symbol": sym, "fundingTime": t, "funding_utc": ms_to_iso(t),
                          "funding_rate": float(r["fundingRate"]),
                          "mark_price": float(r["markPrice"]) if r.get("markPrice") else None,
                          "fetched_utc": fetched, "run_id": meta.run_id}
            end_ms = min(times) - 1
    except BingXAPIError as exc:
        rows = [new[t] for t in sorted(new)]
        append_jsonl(hist_path, rows)  # 已取到的先落地
        return {"ok": False, "added": len(rows), "pages": pages, "error": exc.as_dict()}

    rows = [new[t] for t in sorted(new)]
    append_jsonl(hist_path, rows)
    all_times = sorted(known | set(new))
    return {"ok": True, "added": len(rows), "pages": pages, "stop_reason": stop_reason,
            "n_total": len(all_times), "earliest_utc": ms_to_iso(all_times[0]) if all_times else None,
            "latest_utc": ms_to_iso(all_times[-1]) if all_times else None,
            "_times": all_times}


def find_gaps(times: list[int], interval_h: int | None) -> list[dict]:
    """相鄰結算間隔 > 結算週期（容忍 1 分鐘）即為缺口。週期取當下快照值；歷史上週期若改過會被標出，供人工判讀。"""
    if not interval_h or len(times) < 2:
        return []
    step = interval_h * 3600_000
    return [{"after_utc": ms_to_iso(a), "before_utc": ms_to_iso(b), "missing_intervals": round((b - a) / step - 1, 2)}
            for a, b in zip(times, times[1:]) if b - a > step + 60_000]


def main() -> int:
    meta = RunMeta("funding", PERIOD_S)
    client = Client()
    symbols = WATCHLIST["funding"]
    summary: dict[str, dict] = {}
    n_fail = 0
    for sym in symbols:
        snap = snapshot(client, sym, meta)
        append_jsonl(DATA / "funding" / sym / "snapshots" / f"{utcnow():%Y-%m}.jsonl", [snap])
        hist = backfill_history(client, sym, meta)
        times = hist.pop("_times", [])
        gaps = find_gaps(times, snap.get("interval_h") if snap["ok"] else None)
        gaps_path = DATA / "funding" / sym / "gaps.jsonl"
        prev = read_jsonl(gaps_path)
        if gaps and (not prev or prev[-1].get("gaps") != gaps):  # 缺口狀態有變才寫，避免每 8h 重複同一行
            append_jsonl(gaps_path,
                         [{"v": 1, "checked_utc": iso(utcnow()), "run_id": meta.run_id,
                           "interval_h_assumed": snap.get("interval_h"), "n_gaps": len(gaps), "gaps": gaps}])
        ok = snap["ok"] and hist["ok"]
        n_fail += not ok
        if not ok:
            record_errors("funding", [{"kind": "fetch", "symbol": sym,
                                       "error": snap.get("error") or hist.get("error")}])
        summary[sym] = {"snapshot_ok": snap["ok"], "snapshot_error": snap.get("error"),
                        **hist, "n_gaps": len(gaps)}
        lvl = "info" if ok else "warning"
        log(lvl, f"{sym}: snapshot_ok={snap['ok']} rate={snap.get('last_funding_rate')} "
                 f"history_added={hist['added']} total={hist.get('n_total')} gaps={len(gaps)} "
                 f"err={snap.get('error') or hist.get('error')}")
        if gaps:
            log("warning", f"{sym}: {len(gaps)} 個資金費率缺口（見 data/funding/{sym}/gaps.jsonl）")
    meta.write_run_log({"symbols": symbols, "n_fail": n_fail, "per_symbol": summary})


if __name__ == "__main__":
    sys.exit(run_guarded("funding", main))
