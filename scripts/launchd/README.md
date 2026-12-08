# launchd 排程（**已退役 2026-12-08**：改由 fly.io VM 為唯一寫入者，見 deploy/fly/。以下僅存檔）

**必須從 `~/bdc-runner/bingx-data-collector` 這個專用 clone 執行，不能用 `~/Documents` 下的工作副本。**
macOS TCC 不准 launchd 代理讀 `~/Documents`（實測 `zsh: can't open input file` → exit 127，2026-12-04 18:00 OI 首發因此失敗）。
不採「給 /bin/zsh 完整磁碟取用權」，權限面太大。

安裝／更新：
```
git clone https://github.com/Ice719/bingx-data-collector.git ~/bdc-runner/bingx-data-collector
cd ~/bdc-runner/bingx-data-collector && uv venv --python 3.14 .venv   # 收集器只用標準庫
for f in scripts/launchd/*.plist; do
  cp $f ~/Library/LaunchAgents/; l=$(basename $f .plist)
  launchctl bootout gui/$(id -u)/$l 2>/dev/null; launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$l.plist
done
```
日誌：`~/Library/Logs/bdc/<collector>.log`（包裝層），`launchd-<collector>.err`（包裝層啟動前的錯誤）。
`~/Documents` 下的工作副本要看資料請 `git pull`。
