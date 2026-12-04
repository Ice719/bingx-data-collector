#!/bin/zsh
# launchd 驅動的本機收集器包裝（2026-12-04 起為主要排程器；GH cron 實測 48h 僅 5 次開火，不可依賴）。
#   run.sh <collector> [collector args...]
# 單例鎖 → git pull --rebase → caffeinate -i 執行收集器（BDC_COMMIT=1：長跑中途也會 partial commit）→ commit+push。
# 失敗顯式落 log：~/Library/Logs/bdc/<collector>.log；紅燈由 collector-health 的新鮮度/次數檢查判定。
set -u
C="$1"; shift
REPO="${0:A:h:h:h}"
LOGDIR="$HOME/Library/Logs/bdc"; mkdir -p "$LOGDIR"
LOG="$LOGDIR/$C.log"
LOCK="$HOME/Library/Caches/bdc-locks/$C"
mkdir -p "${LOCK:h}"
exec >>"$LOG" 2>&1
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
export BDC_TRIGGER=launchd BDC_COMMIT=1 BDC_RUN_ID="launchd-$(date -u +%Y%m%dT%H%M%SZ)-$C"
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$PATH"
git pull --rebase --autostash -q origin main || echo "WARN git pull failed"
/usr/bin/caffeinate -i "$REPO/.venv/bin/python" "collectors/$C.py" "$@"
rc=$?
echo "collector rc=$rc"
bash scripts/commit_push.sh "data($C): $BDC_RUN_ID [rc=$rc]"
echo "=== $(date -u +%FT%TZ) end $C rc=$rc"
