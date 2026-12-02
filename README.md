# bingx-data-collector

BingX USDT-M 永續合約**公開行情**收集器。用 GitHub Actions 定時抓取，結果以 JSONL append-only 的形式直接 commit 回本 repo（git-scraping 模式）。

- **只收公開行情**：OI、資金費率、K 線、最佳買賣價。只打不需簽名的 GET 端點，程式碼不讀任何金鑰，也不下單。
- **不含任何策略內容**，所以可以公開。
- 依賴：只用 Python 3.10+ 標準庫，不需要 `pip install`。

## 收集內容

| 收集器 | 排程（UTC） | 輸出 | 為什麼要自己收 |
|---|---|---|---|
| `collectors/oi_snapshot.py` | 每 5 分鐘 | `data/oi/{symbol}/{YYYY-MM-DD}.jsonl` | BingX **沒有 OI 歷史端點**（2026-12-02 實測），錯過的時點永遠補不回來 |
| `collectors/funding.py` | 00:10 / 08:10 / 16:10 | `data/funding/{symbol}/snapshots/{YYYY-MM}.jsonl`、`history.jsonl`、`gaps.jsonl` | 歷史端點保留期有限，而且回應不穩定；每次都整段重翻補洞 |
| `collectors/us_open_book.py` | 週一至五 12:55 與 13:55 | `data/book/{symbol}/{ET日期}.jsonl`、`data/book/_sessions.jsonl` | 美股永續開盤前後的 bid/ask，用來量測價差分布 |
| `scripts/backfill_klines.py` | 不排程（手動） | `data/klines/{symbol}/{interval}.jsonl`、`data/klines/_depth_probe/` | K 線有歷史端點，需要時再回補；`probe` 子指令量測各時框的歷史深度 |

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

## 失敗處理：顯式記錄，不靜默跳過

- 每個 symbol 每次執行**一定寫一行**：成功是 `ok:true`，失敗是 `ok:false` 並附 `error`（含 endpoint、HTTP 狀態、BingX code）。
- 收集器有失敗時，資料和 run log 照樣先 commit，接著 workflow 以紅燈結束（`::error::`）。
- 盤口錄製如果因為落後排程而跳過某個 tick，會寫一行 `kind:"tick_skipped"`；晚啟動會在整場標 `late_start_s`；整個視窗都錯過會記 `missed_window`。
- 每場盤口錄製結束後逐檔統計：沒有任何成功報價記為 `no_quotes`，`lastUpdateId` 整場不變記為 `quote_frozen`。這兩項是「交易時段」查證（V2）的直接證據。
- 並行 commit 衝突：先 `git pull --rebase --autostash` 再重試 push，最多 6 次。全部失敗就 `::error::`。

## 美股盤口與夏令時間

GitHub 的 cron 只能寫 UTC，所以設了兩個 cron：12:55 UTC 對應 EDT，13:55 UTC 對應 EST。程式啟動時判斷今天紐約實行的是哪一個偏移，不適用的那個 cron 會在 run log 寫 `skipped_dst_twin` 後正常結束。錄製視窗是 09:20–10:50 ET，每 10 秒對每檔抓一次 `bookTicker`，請求之間至少間隔 1 秒。

**沒有處理美股休市日曆**：休市日照樣錄，讓資料自己呈現當天的狀況。

## 已知 BingX 端點行為（2026-12-02 實測）

- `GET /openApi/swap/v3/quote/openInterest`：不帶 symbol 時回傳全市場快照（1,349 個合約）。`startTime`/`endTime` 參數會被忽略，**沒有歷史**。`*Hist` 一類的路徑回 `100400 api is not exist`。
- `GET /openApi/swap/v2/quote/fundingRate`：`startTime` 被忽略，`endTime` 有效（回傳 ≤ endTime 的最新 N 筆）。超出保留期時回 `data:null`。**回應不穩定**：同一請求曾分別回 1,000 筆與 903 筆，也曾對有資料的區間回空。
- `GET /openApi/swap/v3/quote/klines`：帶 `endTime` 時回傳 ≤ endTime 的最後 `limit` 根，排序是新到舊。`endTime` 搭配 `limit=1` 時會少回一根。
- `GET /openApi/swap/v2/quote/bookTicker`：必須帶 symbol。

## 本地執行與測試

```bash
python3 -m unittest discover -s tests          # 離線單元測試
BDC_DATA_DIR=/tmp/bdc python3 collectors/oi_snapshot.py
python3 scripts/backfill_klines.py probe --symbols BTC-USDT --intervals 1h,1d
```

## 已知限制

- GitHub Actions 的排程不保證準時，也可能整次跳過。5 分鐘 OI 序列實際上是「約 5 分鐘、有缺口」，缺口要看 run log。
- 公開 repo 如果 60 天沒有活動，GitHub 會停用排程；本 repo 每 5 分鐘有 commit，正常情況下不會觸發。
- GitHub 的 runner 位在美國機房。如果 BingX 封鎖這些 IP，所有資料列都會是 `ok:false`，workflow 也會紅燈，不會被靜默吞掉。
