# bdc-collector fly releases（留檔）

machine `7813102f645798`（nrt）。操作者欄記帳號歸屬，不記 email。

| release | 時間 (UTC) | machine version | image (尾碼) | 操作者 | 內容 / 備註 |
|---|---|---|---|---|---|
| v1 | 2026-12-08 08:20 | 1 | `…RJ3RTA2AAC06GFQQFH9M` | owner 帳號 | 初次上 fly |
| v2 | 2026-12-08 18:32 | 2 | `…TD22X667R253KKERQ15P` | owner 帳號 | |
| v3 | 2026-12-27 09:38:45 | 3 | `…T88W26Z2DMNEKXMMNA56` | owner 帳號（是否本人親手操作：**待使用者確認**） | sched 加 alt_book×4。重啟 SIGINT 中斷 08:00 OI run（09:35 後；09:40–09:55 共 4 槽遺失）。不含 funding_tripwire、run.sh 逾時包裝 |
| v4 | 2026-12-27 16:03:26 | 4 | `…W3VAZ5MCG9291JJGZ5YMK2` | owner 帳號（使用者本人） | 含 funding_tripwire（00:20 UTC）、run.sh 逾時包裝（41fcc71/6b31783）。重啟於 16:03:36 中斷剛起跑的 16:00 OI run（約 3.5 分鐘樣本，16:00–18:00 槽遺失） |

教訓：deploy 一律放在 OI run 結束（:55 奇數時）後、下一 run 起跑（偶數整點）前，即 HH:56–HH:59。
