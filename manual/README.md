# 零費月手動交易日誌（manual_trades.jsonl）

用途：零費月期間的手動交易記帳，事後與盤口 go/no-go（`reports/gonogo_2026-12-08_10.md`）對照，驗證「refund − 有效價差」是否真的為正。
一筆**來回**（進場＋出場）記一行 JSON，追加到 `manual/manual_trades.jsonl`（append-only，不改舊行；記錯就追加一行 `"void": "<trade_id>"`）。

## 欄位
| 欄位 | 必填 | 說明 |
|---|---|---|
| `trade_id` | ✓ | 自訂唯一編號，例 `2026-12-22-01` |
| `symbol` | ✓ | BingX 合約代號，例 `NCSKAAPL2USD-USDT` |
| `side` | ✓ | `LONG` / `SHORT` |
| `qty` | ✓ | 數量（標的單位，非 USDT） |
| `entry_ts_utc` / `exit_ts_utc` | ✓ | ISO 8601 UTC，例 `2026-12-22T14:31:05Z`（台北時間 −8 小時） |
| `entry_px` / `exit_px` | ✓ | 實際成交均價（訂單詳情） |
| `entry_order` / `exit_order` | ✓ | `taker`（市價/吃單）或 `maker`（掛單成交） |
| `entry_bid` / `entry_ask` | ✓ | 下單**當下**最佳買/賣價（截圖或盤口讀數） |
| `exit_bid` / `exit_ask` | ✓ | 出場當下最佳買/賣價 |
| `fee_paid_usdt` | ✓ | 兩腿實際手續費合計（帳單），零費月應為 0 或負 |
| `refund_est_usdt` | 自動 | 留空；`scripts/manual_trades_check.py` 以 0.0045%/腿 × 兩腿名目估算 |
| `note` | | 任意備註（為何進場、是否偏離計畫） |

## 檢查與彙總
```bash
python3 scripts/manual_trades_check.py            # 驗欄位、算每筆 refund 估計、當下價差 bps、實際滑價 bps、淨 bps
```
- 當下價差 bps = (ask − bid) / mid × 10⁴（進、出各一）；**實際滑價** = 成交價相對 mid 的不利偏移（bps）。
- 淨 bps（不含方向損益）= refund 0.45 × 2 − 兩腿實際滑價 − 手續費 bps。這是零費月方案的成本面驗證；方向損益另列。
- 名目上限以 go/no-go 報告「建議名目上限」為準（例：GOLD $322、TSLA $100、META/NVDA 不做 taker）。

範例見 `manual/TEMPLATE.jsonl`（僅範例，不是交易紀錄）。
