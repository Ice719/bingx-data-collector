#!/usr/bin/env bash
# VM 上的收集器包裝：單例鎖 → pull（經 commit_push 的 repo 級 git 鎖）→ 執行收集器（BDC_COMMIT=1：長跑中途 partial commit）→ commit+push。
#   run.sh <collector> [collector args...]
# 日誌：/data/logs/<collector>.log 與機器 stdout（fly logs）。
set -u
C="$1"; shift
REPO=/data/repo
LOG=/data/logs/$C.log
LOCK=/data/locks/$C
mkdir -p /data/logs /data/locks
exec > >(tee -a "$LOG") 2>&1
echo "=== $(date -u +%FT%TZ) start $C $*"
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
bash scripts/commit_push.sh --pull-only || echo "WARN git pull failed"
python3 "collectors/$C.py" "$@"
rc=$?
echo "collector rc=$rc"
# 每晚盤口報告落 repo（2026-12-09 裁決）；邏輯在 repo 腳本內，git pull 即更新。
if [ "$C" = "us_open_book" ]; then bash scripts/session_report.sh "$BDC_RUN_ID" || true; fi
bash scripts/commit_push.sh "data($C): $BDC_RUN_ID [rc=$rc]"
# 健康檢查告警出口（條件不變：health rc≠0 即紅燈）。HC_PING_URL_BDC_HEALTH 設了才用（healthchecks.io）。
if [ "$C" = "health" ] && [ -n "${HC_PING_URL_BDC_HEALTH:-}" ]; then
  if [ $rc -eq 0 ]; then curl -fsS -m 10 "$HC_PING_URL_BDC_HEALTH" >/dev/null; else curl -fsS -m 10 "$HC_PING_URL_BDC_HEALTH/fail" >/dev/null; fi || echo "WARN hc ping failed"
fi
echo "=== $(date -u +%FT%TZ) end $C rc=$rc"
