#!/usr/bin/env bash
# 把 data/ 的變更 commit 並推回 main。並行 workflow 造成的推送衝突用 pull --rebase 重試。
# 各收集器寫不同子目錄（且同一收集器有 concurrency 鎖），rebase 理論上不會有內容衝突；
# 真的衝突或重試用盡 → ::warning::（exit 0）；紅燈統一由 collector-health 依新鮮度判定。
set -uo pipefail
msg="${1:-data update}"
cd "$(dirname "$0")/.."
# 本機 launchd：多個收集器可能同時 commit/pull（同一 clone），用 repo 內目錄鎖序列化 git 操作（最多等 10 分鐘；持有者已死則回收）。
GL="$(git rev-parse --git-dir)/bdc-git-lock"
for _ in $(seq 1 300); do
  if mkdir "$GL" 2>/dev/null; then echo $$ > "$GL/pid"; trap 'rm -rf "$GL"' EXIT; break; fi
  if [ -f "$GL/pid" ] && ! kill -0 "$(cat "$GL/pid" 2>/dev/null)" 2>/dev/null; then rm -rf "$GL"; continue; fi
  sleep 2
done
# 自癒：上一輪若留下卡住的 rebase（2026-12-04 事件：rebase 中途 commit 的資料在 abort 時被丟成 dangling），
# 先把 rebase 期間的工作樹另存成 stash 再 abort，避免在 rebase 狀態下繼續 commit。
GD="$(git rev-parse --git-dir)"
if [ -d "$GD/rebase-merge" ] || [ -d "$GD/rebase-apply" ]; then
  echo "::warning::stale rebase found → stash worktree + abort"
  git stash push -q -m "bdc-stale-rebase-$(date -u +%FT%TZ)" -- data 2>/dev/null || true
  git rebase --abort 2>/dev/null || rm -rf "$GD/rebase-merge" "$GD/rebase-apply"
fi
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
fi
if [ "$msg" = "--pull-only" ]; then git pull --rebase --autostash -q origin main; exit $?; fi
git add data $( [ -d reports ] && echo reports )
if git diff --cached --quiet; then
  echo "nothing to commit"
  exit 0
fi
git commit -q -m "$msg"
for i in 1 2 3 4 5 6; do
  if git pull --rebase --autostash -q origin main && git push -q origin HEAD:main; then
    echo "pushed (attempt $i)"
    exit 0
  fi
  git rebase --abort 2>/dev/null || true
  s=$(( (RANDOM % 8) + 3 * i ))
  echo "::warning::push attempt $i failed; retry in ${s}s"
  sleep "$s"
done
# 不亮紅燈：資料會停在這次 run 之前，由每日 collector-health 的「新鮮度」檢查抓出來。
echo "::warning::push failed after 6 attempts; data from this run is LOST (health check will flag staleness)"
exit 0
