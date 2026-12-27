#!/usr/bin/env bash
# VM 上的收集器包裝：單例鎖 → pull（經 commit_push 的 repo 級 git 鎖）→ 執行收集器（BDC_COMMIT=1：長跑中途 partial commit）→ commit+push。
#   run.sh <collector> [collector args...]
# 日誌：/data/logs/<collector>.log 與機器 stdout（fly logs）。
# 2026-12-27 硬性超時（擁有者指示）。註：觸發本項的「OI 08:00 槽未推送」事後查明不是掛起，而是 09:39 UTC 的 deploy 重啟中斷了該 run（fly logs）；超時包裝仍保留作為掛起防線：收集器執行超過該槽長度即 kill（TERM，30 秒後 KILL），
#   記 TIMEOUT_KILL 到日誌、data/_runs/<collector>/<YYYY-MM>.jsonl（run manifest）與 data/_errors/<collector>/（health 計入），
#   然後照常 commit 已落地的資料並釋放單例鎖 → 掛起永不吞噬後續槽位。git pull/push 也各自限時。
# 測試用環境變數：BDC_ROOT（預設 /data）、BDC_SKIP_GIT=1（略過 pull/commit）、BDC_MAX_S（覆寫上限秒數）。
set -u
C="$1"; shift
ROOT="${BDC_ROOT:-/data}"
REPO=$ROOT/repo
LOG=$ROOT/logs/$C.log
LOCK=$ROOT/locks/$C
mkdir -p "$ROOT/logs" "$ROOT/locks"
# 每個收集器的槽長（秒）＝ 硬性上限。oi_snapshot 每 2h 一槽、正常 run 約 115 分結束。
case "$C" in
  oi_snapshot)      DEF_MAX=7200 ;;
  us_open_book)     DEF_MAX=7200 ;;   # 視窗 90 分 + 開跑前最多等 15 分
  funding)          DEF_MAX=1800 ;;
  health)           DEF_MAX=1800 ;;
  alt_book)         DEF_MAX=1800 ;;
  funding_tripwire) DEF_MAX=1800 ;;
  *)                DEF_MAX=3600 ;;
esac
MAX_S="${BDC_MAX_S:-$DEF_MAX}"
GIT_MAX_S=300
exec > >(tee -a "$LOG") 2>&1
echo "=== $(date -u +%FT%TZ) start $C $* (max ${MAX_S}s)"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -f "$LOCK/pid" ] && kill -0 "$(cat "$LOCK/pid")" 2>/dev/null; then
    echo "already running (pid $(cat "$LOCK/pid")) → skip"; exit 0
  fi
  echo "stale lock → reclaim"; rm -rf "$LOCK"; mkdir "$LOCK"
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT
cd "$REPO" || exit 1
export BDC_TRIGGER="${BDC_TRIGGER:-vm}" BDC_COMMIT=1 BDC_RUN_ID="vm-$(date -u +%Y%m%dT%H%M%SZ)-$C"
if [ "${BDC_SKIP_GIT:-0}" != "1" ]; then
  timeout --kill-after=30 "$GIT_MAX_S" bash scripts/commit_push.sh --pull-only || echo "WARN git pull failed or timed out"
fi
timeout --signal=TERM --kill-after=30 "$MAX_S" python3 "collectors/$C.py" "$@"
rc=$?
if [ $rc -eq 124 ] || [ $rc -eq 137 ]; then
  now=$(date -u +%FT%TZ); mon=$(date -u +%Y-%m)
  echo "TIMEOUT_KILL $C after ${MAX_S}s (rc=$rc)"
  mkdir -p "data/_runs/$C" "data/_errors/$C"
  line="{\"v\":1,\"collector\":\"$C\",\"run_id\":\"$BDC_RUN_ID\",\"status\":\"TIMEOUT_KILL\",\"max_s\":$MAX_S,\"rc\":$rc,\"finished_utc\":\"$now\"}"
  echo "$line" >> "data/_runs/$C/$mon.jsonl"
  echo "{\"v\":1,\"kind\":\"timeout_kill\",\"collector\":\"$C\",\"run_id\":\"$BDC_RUN_ID\",\"max_s\":$MAX_S,\"recorded_utc\":\"$now\"}" >> "data/_errors/$C/$mon.jsonl"
fi
echo "collector rc=$rc"
if [ "${BDC_SKIP_GIT:-0}" != "1" ]; then
  # 每晚盤口報告落 repo（2026-12-09 裁決）；邏輯在 repo 腳本內，git pull 即更新。
  if [ "$C" = "us_open_book" ]; then timeout 600 bash scripts/session_report.sh "$BDC_RUN_ID" || true; fi
  timeout --kill-after=30 "$GIT_MAX_S" bash scripts/commit_push.sh "data($C): $BDC_RUN_ID [rc=$rc]" || echo "WARN commit/push failed or timed out"
fi
# 健康檢查告警出口（條件不變：health rc≠0 即紅燈）。HC_PING_URL_BDC_HEALTH 設了才用（healthchecks.io）。
if [ "$C" = "health" ] && [ -n "${HC_PING_URL_BDC_HEALTH:-}" ]; then
  if [ $rc -eq 0 ]; then curl -fsS -m 10 "$HC_PING_URL_BDC_HEALTH" >/dev/null; else curl -fsS -m 10 "$HC_PING_URL_BDC_HEALTH/fail" >/dev/null; fi || echo "WARN hc ping failed"
fi
echo "=== $(date -u +%FT%TZ) end $C rc=$rc"
