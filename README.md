# bingx-data-collector

BingX USDT-M 永續合約**公開行情**收集器。用 GitHub Actions 定時抓取，結果以 JSONL append-only 的形式直接 commit 回本 repo（git-scraping 模式）。

- **只收公開行情**：OI、資金費率、K 線、最佳買賣價。只打不需簽名的 GET 端點，程式碼不讀任何金鑰，也不下單。
- **不含任何策略內容**，所以可以公開。
- 依賴：只用 Python 3.10+ 標準庫，不需要 `pip install`。

## 收集內容

| 收集器 | 排程（UTC） | 輸出 | 為什麼要自己收 |
|---|---|---|---|
| `collectors/oi_snapshot.py` | 每 2 小時起一個 run，run 內每 5 分鐘取樣、持續 2 小時（長跑式） | `data/oi/{symbol}/{YYYY-MM-DD}.jsonl` | BingX **沒有 OI 歷史端點**（2026-12-02 實測），錯過的時點永遠補不回來 |
| `collectors/funding.py` | 00:10 / 08:10 / 16:10 | `data/funding/{symbol}/snapshots/{YYYY-MM}.jsonl`、`history.jsonl`、`gaps.jsonl` | 歷史端點保留期有限，而且回應不穩定；每次都整段重翻補洞 |
| `collectors/us_open_book.py` | 週一至五 12:55 與 13:55 | `data/book_depth/{symbol}/{ET日期}.jsonl`、`data/book_depth/_sessions.jsonl` | 美股永續開盤前後的**前 10 檔**盤口，並預算吃穿 $100 / $500 / $1000 名目的有效價差。舊版 `data/book/`（v1，只有最佳檔）保留，不回溯 |
| `collectors/health.py` | 每日 17:10 | `data/_health/{YYYY-MM}.jsonl` | **整個 repo 唯一會亮紅燈的地方**，見下方「告警」 |
| `scripts/backfill_klines.py backfill` | 不排程（手動，需要 `requirements-backfill.txt`） | `data/klines/{symbol}/{interval}.parquet` + `.meta.json` | 全深度回補；可中斷續跑；未收盤的最新一根會排除 |
| `scripts/backfill_klines.py probe` | 每週三 03:30（`retention-probe`） | `data/retention_probe.jsonl` | 量測各時框「最早可得 K 線」，用來驗證保留窗是不是滾動的（V9） |

每次執行都會在 `data/_runs/{collector}/{YYYY-MM}.jsonl` 寫一行 run log。**如果某個排程時段在 run log 裡沒有對應的行，代表那次根本沒跑**，斷檔分析以此為準。

watchlist 在 `watchlist.json`，改完 commit 即可。新加的標的從下一次排程開始收，沒有回溯（OI 和盤口本來就沒有歷史可補）。

## 時間戳：排程時間 vs 實際時間（degraded 原則）

GitHub Actions 的排程常常延遲數分鐘到數十分鐘，偶爾會整次跳過；而且它**不會告訴我們原本排定的時刻**。每筆資料因此同時記錄這幾個欄位：

| 欄位 | 意義 |
|---|---|
| `sched_slot_utc` | 推定的排程槽 = floor(run 建立時間, 排程週期)。**這是推定值**：如果延遲超過一個週期，會推成較晚的槽 |
| `run_created_utc` | GitHub 建立這次 run 的時間（透過 API 取得；取不到時為 null，並在 `degraded_reasons` 寫 `run_created_unavailable`） |
| `fetched_utc` | 實際拿到交易所回應的時間。**分析一律用這個或交易所時間 `exch_ts`** |
| `lag_s` | fetched − sched_slot |
| `degraded` / `degraded_reasons` | 例如 `late_vs_slot>300s` |

手動觸發（`workflow_dispatch`）沒有排程槽，`sched_slot_utc` 為 null。

## 失敗處理與告警：失敗留在資料裡，紅燈只來自 health

- 每個 symbol 每次執行**一定寫一行**：成功是 `ok:true`，失敗是 `ok:false` 並附 `error`（含 endpoint、HTTP 狀態、BingX code）。失敗同時另存一份到 `data/_errors/{collector}/{YYYY-MM}.jsonl`。
- **三個收集 workflow 一律以 exit 0 結束**，連程式崩潰也一樣：崩潰會記成 `kind:"crash"`。push 重試用盡時只發 `::warning::`。原因是若每 5 分鐘失敗就亮一次紅燈，BingX 一故障就會一天寄出幾百封信。
- **`collector-health` 每天跑一次**，檢查各資料流的新鮮度、24 小時錯誤率、OI 的排程執行次數（理論上每天 288 次）、崩潰次數。任何一項超過閾值才亮紅燈，所以告警信每天最多一輪。閾值寫在 `collectors/health.py` 的 `CHECKS`。
- 故障演練：
  - 收集器的 `workflow_dispatch` 有 `simulate_failure` 選項，會打到不存在的主機。產生的列會標 `simulated:true`，health 計算時會排除。
  - health 的 `as_of` 選項會以指定時刻當作「現在」來判定，可以在不動任何資料的情況下演練「資料過期 → 紅燈」。
- 盤口錄製如果因為落後排程而跳過某個 tick，會寫一行 `kind:"tick_skipped"`；晚啟動會在整場標 `late_start_s`；整個視窗都錯過會記 `missed_window`。
- 並行 commit 衝突：先 `git pull --rebase --autostash` 再重試 push，最多 6 次。

## 美股盤口與夏令時間

GitHub 的 cron 只能寫 UTC，所以設了兩個 cron：12:55 UTC 對應 EDT，13:55 UTC 對應 EST。程式啟動時判斷今天紐約實行的是哪一個偏移，不適用的那個 cron 會在 run log 寫 `skipped_dst_twin` 後正常結束。錄製視窗是 09:20–10:50 ET，每 10 秒對每檔抓一次 `bookTicker`，請求之間至少間隔 1 秒。

**沒有處理美股休市日曆**：休市日照樣錄，讓資料自己呈現當天的狀況。

## 已知 BingX 端點行為（2026-12-02 實測）

- `GET /openApi/swap/v3/quote/openInterest`：不帶 symbol 時回傳全市場快照（1,349 個合約）。`startTime`/`endTime` 參數會被忽略，**沒有歷史**。`*Hist` 一類的路徑回 `100400 api is not exist`。
- `GET /openApi/swap/v2/quote/fundingRate`：`startTime` 被忽略，`endTime` 有效（回傳 ≤ endTime 的最新 N 筆）。超出保留期時回 `data:null`。**回應不穩定**：同一請求曾分別回 1,000 筆與 903 筆，也曾對有資料的區間回空。
- `GET /openApi/swap/v3/quote/klines`：帶 `endTime` 時回傳 ≤ endTime 的最後 `limit` 根，排序是新到舊。兩個怪癖：
  - `endTime` 搭配 `limit=1` 會少回一根。
  - `endTime` 落在最舊一根之前（數小時內）時，**仍會回傳那根**（它的 time 大於 endTime）。不過濾的話往回翻頁會原地打轉。
- 連續請求約 1 分鐘後，會回 `HTTP 200` 加 `code=100410 "请稍后重试"`（限流）。客戶端會退避重試，回補腳本也會自動放慢。
- `GET /openApi/swap/v2/quote/depth?limit=10`：bids 由高到低、asks 由低到高；qty 是標的單位（名目 = 價 × 量）。
- `GET /openApi/swap/v2/quote/bookTicker`：必須帶 symbol。

## 本地執行與測試

```bash
python3 -m unittest discover -s tests          # 離線單元測試
uv venv .venv && uv pip install --python .venv/bin/python -r requirements-backfill.txt
.venv/bin/python scripts/backfill_klines.py backfill --symbols BTC-USDT --intervals 4h,1m
BDC_DATA_DIR=/tmp/bdc python3 collectors/oi_snapshot.py
python3 scripts/backfill_klines.py probe --symbols BTC-USDT --intervals 1h,1d
```

## 已知限制

- GitHub Actions 的排程不保證準時，也可能整次跳過。2026-12-02 實測：本 repo 建立後數小時內，**所有 cron（包括 8 小時一次的 funding）一次都沒觸發過**。OI 因此改成長跑式，但 run 與 run 之間仍可能有缺口，由 health 的「每日樣本數 ≥200」門檻監控。
- 公開 repo 如果 60 天沒有活動，GitHub 會停用排程；本 repo 每 5 分鐘有 commit，正常情況下不會觸發。
- GitHub 的 runner 位在美國機房。如果 BingX 封鎖這些 IP，所有資料列都會是 `ok:false`，workflow 也會紅燈，不會被靜默吞掉。
