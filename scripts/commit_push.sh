#!/usr/bin/env bash
# 把 data/ 的變更 commit 並推回 main。並行 workflow 造成的推送衝突用 pull --rebase 重試。
# 各收集器寫不同子目錄（且同一收集器有 concurrency 鎖），rebase 理論上不會有內容衝突；
# 真的衝突或重試用盡 → ::warning::（exit 0）；紅燈統一由 collector-health 依新鮮度判定。
set -uo pipefail
msg="${1:-data update}"
cd "$(dirname "$0")/.."
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
fi
git add data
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
